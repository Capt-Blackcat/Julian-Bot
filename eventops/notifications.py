"""Explicit destinations and persisted delivery for posts and reminders."""

import json
import logging
import time
from hashlib import blake2s

import discord

from .access import staff, staff_channel, verified_member
from .bot_feedback import dm_text
from .domain import (
    EVENT_SIDE,
    UserError,
    active_task,
    assigned_member,
    audience_ids,
    fetch_one,
    record_change,
)
from .reminder_intervals import MAX_OFFSET, normalize_offsets, parse_offsets
from .select_search import SearchableSelect


def event_offsets(text, unit="мин"):
    try:
        return parse_offsets(text, unit)
    except ValueError as exc:
        raise UserError(str(exc)) from exc


def checked_offsets(offsets, kind):
    if kind not in ("discord", "internal") and 0 in offsets:
        raise UserError("Для срока укажи положительный интервал.")
    try:
        return normalize_offsets(offsets)
    except ValueError as exc:
        raise UserError(str(exc)) from exc


log = logging.getLogger(__name__)
TEXT_CHANNEL_TYPES = (discord.ChannelType.text, discord.ChannelType.news)
REMINDER_TYPES = {
    "discord": "Начало события в Discord",
    "internal": "Начало события только в календаре Julian",
    "event_deadline": "Срок завершения подготовки события",
    "task_deadline": "Срок выполнения задачи",
}
EVENT_REMINDERS = ("discord", "internal", "event_deadline")
REMINDER_OFFSETS = {1440: "За день", 60: "За час", 15: "За 15 минут"}

UPCOMING = {
    "discord": """
        SELECT e.id AS event_id,e.discord_id AS subject_id,e.discord_id AS native_id,
               e.title,e.starts AS due,r.ends AS end_time,r.status='active' AS started,
               a.channel_id AS post_channel,e.reminder_offsets AS event_offsets
        FROM events e JOIN role_events r ON r.id=e.discord_id
        LEFT JOIN event_announcements a ON a.native_id=e.discord_id
        WHERE e.archived=0 AND e.state IN ('draft','planning','ready','live')
          AND r.status IN ('scheduled','active')
          AND e.starts>? AND e.starts<=?
    """,
    "internal": f"""
        SELECT {EVENT_SIDE} AS side,id AS event_id,id AS subject_id,e.discord_id AS native_id,
               EXISTS (SELECT 1 FROM meeting_sessions WHERE event_id=e.id) AS invited,
               title,starts AS due,CASE WHEN open_end=0 THEN ends END AS end_time,
               state='live' AS started,
               e.reminder_offsets AS event_offsets
        FROM events e
        WHERE archived=0 AND project=0 AND discord_id IS NULL
          AND state IN ('draft','planning','ready','live')
          AND starts>? AND starts<=?
    """,
    "event_deadline": f"""
        SELECT {EVENT_SIDE} AS side,id AS event_id,id AS subject_id,e.discord_id AS native_id,
               title,deadline AS due
        FROM events e
        WHERE archived=0 AND project=0 AND state NOT IN ('done','canceled')
          AND deadline>? AND deadline<=?
    """,
    "task_deadline": f"""
        SELECT {EVENT_SIDE} AS side,t.id AS subject_id,t.title,t.deadline AS due,t.creator_id,
               t.role_ids,
               CASE t.reminder_mode WHEN 'custom' THEN t.reminder_config
                 WHEN 'group' THEN (SELECT g.task_reminders FROM groups g JOIN event_groups m
                                    ON m.group_id=g.id WHERE m.event_id=e.id AND
                                    g.id=t.reminder_group AND g.archived=0) END AS config,
               (SELECT group_concat(user_id) FROM task_assignees WHERE task_id=t.id) AS assignees
        FROM tasks t JOIN events e ON e.id=t.event_id
        WHERE t.archived=0 AND t.reminder_mode!='off' AND t.state!='done'
          AND e.archived=0 AND e.state NOT IN ('done','canceled') AND t.deadline>? AND t.deadline<=?
    """,
}


GROUP_REMINDERS = """
    SELECT upcoming.*, COALESCE((
        SELECT json_group_array(json_object(
            'channel_id', channel_id, 'offsets', json(offsets), 'role_id', role_id,
            'user_id', NULL, 'send_dm', send_dm
        )) FROM (
            SELECT r.channel_id,r.offsets,r.role_id,r.send_dm FROM event_groups m
            JOIN group_event_reminders r ON r.group_id=m.group_id AND r.kind=?
            JOIN groups g ON g.id=m.group_id AND g.archived=0
            WHERE m.event_id=upcoming.event_id ORDER BY m.group_id
        )
    ), '[]') AS group_settings FROM ({upcoming}) AS upcoming
"""


async def save_group_reminder(
    db,
    guild,
    actor,
    organizer_role,
    event_role,
    group_id,
    kind,
    *,
    channel_id=None,
    offsets=(),
    role_id=None,
    send_dm=False,
):
    if kind not in EVENT_REMINDERS:
        raise UserError("Выбери тип напоминания о событии.")
    async with db.transaction() as conn:
        group = await fetch_one(
            conn, "SELECT side FROM groups WHERE id=? AND archived=0", (group_id,)
        )
        if not group:
            raise UserError("Группа удалена. Выбери другую группу.")
        if kind == "discord" and group["side"] != "MEM":
            raise UserError("События Discord доступны группам MEM.")
        if channel_id is not None:
            offsets = checked_offsets(offsets, kind)
            audience = role_id or (event_role if kind == "discord" else None)
            if send_dm and not audience:
                raise UserError("Для личных напоминаний выберите роль участников.")
            event_destination(guild, channel_id, audience, actor=actor)
            await conn.execute(
                "INSERT INTO group_event_reminders"
                "(group_id,kind,channel_id,offsets,role_id,send_dm) "
                "VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(group_id,kind) DO UPDATE SET channel_id=excluded.channel_id, "
                "offsets=excluded.offsets,role_id=excluded.role_id,send_dm=excluded.send_dm",
                (
                    group_id,
                    kind,
                    channel_id,
                    json.dumps(sorted(set(offsets))),
                    role_id,
                    int(send_dm),
                ),
            )
        else:
            await conn.execute(
                "DELETE FROM group_event_reminders WHERE group_id=? AND kind=?", (group_id, kind)
            )
        await record_change(
            conn,
            actor.id,
            "settings",
            "group.event_reminders",
            "group",
            group_id,
            {"kind": kind, "channel": channel_id},
        )


def destination(guild, channel_id, role_id=None, *, actor=None, publication_role_id=None):
    channel = guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel) or channel.type not in TEXT_CHANNEL_TYPES:
        raise UserError("Выбери текстовый канал.")
    if actor is not None:
        access = channel.permissions_for(actor)
        delegated = (
            channel.type == discord.ChannelType.news
            and publication_role_id not in (None, guild.id)
            and any(r.id == publication_role_id for r in getattr(actor, "roles", ()))
        )
        if not access.view_channel or not (access.send_messages or delegated):
            raise UserError("У тебя нет доступа к отправке в этот канал.")
    permissions = channel.permissions_for(guild.me)
    if not permissions.view_channel or not permissions.send_messages:
        raise UserError("Julian нужны права видеть канал и отправлять сообщения.")
    role = guild.get_role(role_id) if role_id else None
    if role_id:
        if role is None or role.id == guild.id:
            raise UserError("Выбери существующую роль сервера.")
        if not role.mentionable and not permissions.mention_everyone:
            raise UserError(
                f"Julian не может упомянуть роль {role.name}. "
                "Проверь её настройки или права в канале."
            )
    return channel, role


async def publication_destination(bot, guild, channel_id, role_id=None, *, actor):
    settings = await bot.db.one("SELECT publication_role_id FROM instance WHERE id=1")
    return destination(
        guild,
        channel_id,
        role_id,
        actor=actor,
        publication_role_id=(settings or {}).get("publication_role_id"),
    )


def event_destination(guild, channel_id, role_id=None, *, actor=None):
    channel, _ = destination(guild, channel_id, actor=actor)
    role = guild.get_role(role_id) if role_id else None
    if role_id and (role is None or role_id == guild.id):
        if actor is not None:
            raise UserError("Выберите отдельную существующую роль участников.")
        # A deleted role cancels the mention, while the configured channel still works.
        role = None
    if role and not role.mentionable and not channel.permissions_for(guild.me).mention_everyone:
        role = None
    return channel, role


def delivery_select(send_dm):
    return SearchableSelect(
        options=[
            discord.SelectOption(label="Только канал", value="channel", default=not send_dm),
            discord.SelectOption(
                label="Канал и ЛС участникам", value="both", default=bool(send_dm)
            ),
        ]
    )


def discord_event_url(guild_id, native_id):
    return f"https://discord.com/events/{guild_id}/{native_id}"


def subscription_allows(start, minutes, joined):
    if joined is None:
        return True
    scheduled = start - minutes * 60
    return scheduled > joined and (minutes <= 120 or scheduled >= joined + 86400)


def due_offsets(offsets, due, now):
    if now >= due:
        return [0] if 0 in offsets else []
    return [minutes for minutes in offsets if due - minutes * 60 <= now]


def event_notice(guild_id, kind, row, private, minutes=None):
    title = (
        ""
        if private
        else " · **"
        + discord.utils.escape_mentions(discord.utils.escape_markdown(row["title"]))
        + "**"
    )
    url = "\n" + discord_event_url(guild_id, row["subject_id"]) if kind == "discord" else ""
    label = "▶️ Событие началось" if minutes == 0 else f"🔔 {REMINDER_TYPES[kind]}"
    return f"{label}{title}\n<t:{row['due']}:F> (<t:{row['due']}:R>){url}"


def nonce_for(*key):
    return blake2s(":".join(map(str, key)).encode(), digest_size=10).hexdigest()


def mention_content(role, users):
    tags = ([role.mention] if role else []) + [member.mention for member in users]
    allowed = discord.AllowedMentions(
        everyone=False, roles=[role] if role else False, users=users, replied_user=False
    )
    return " ".join(tags), allowed


async def post_preferences(db, *, channel_id=None, role_id=None):
    saved = await db.one("SELECT channel_id,role_id FROM announcement_defaults WHERE id=1")
    return (
        channel_id if channel_id is not None else saved["channel_id"] if saved else None,
        role_id if role_id is not None else saved["role_id"] if saved else None,
    )


class Notifier:
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.cursors = {}

    async def settings(self, kind):
        row = await self.db.one("SELECT * FROM reminder_settings WHERE kind=?", (kind,))
        if row is not None:
            row["offsets"] = json.loads(row["offsets"])
            return row
        return dict(
            channel_id=None,
            offsets=list(REMINDER_OFFSETS) if kind == "discord" else [],
            role_id=None,
            user_id=None,
            send_dm=kind == "discord" and bool(self.bot.config.event_role_id),
        )

    async def configure(
        self, kind, offsets, *, channel_id, role_id=None, user_id=None, send_dm=False, actor=None
    ):
        if kind not in REMINDER_TYPES:
            raise UserError("Выбери тип напоминания.")
        offsets = checked_offsets(offsets, kind)
        if kind == "discord":
            user_id = None
        elif channel_id is None:
            raise UserError("Выбери канал для напоминаний.")
        if send_dm and not (role_id or kind == "discord" and self.bot.config.event_role_id):
            raise UserError("Для личных напоминаний выберите роль участников.")
        from .domain import record_change

        async with self.db.transaction() as conn:
            await conn.execute(
                "INSERT INTO reminder_settings(kind,channel_id,offsets,role_id,user_id,send_dm) "
                "VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(kind) DO UPDATE SET channel_id=excluded.channel_id,"
                "offsets=excluded.offsets,role_id=excluded.role_id,user_id=excluded.user_id,"
                "send_dm=excluded.send_dm",
                (
                    kind,
                    channel_id,
                    json.dumps(sorted(set(offsets))),
                    role_id,
                    user_id,
                    int(send_dm),
                ),
            )

            await record_change(
                conn,
                actor,
                "settings",
                "reminder.configure",
                "guild",
                self.bot.config.guild_id,
                {"kind": kind},
            )

    async def disable(self, kind, *, actor=None):
        from .domain import record_change

        if kind == "discord":
            raise UserError("Напоминания о событиях Discord всегда включены.")
        async with self.db.transaction() as conn:
            cur = await conn.execute("DELETE FROM reminder_settings WHERE kind=?", (kind,))
            if cur.rowcount:
                await record_change(
                    conn,
                    actor,
                    "settings",
                    "reminder.disable",
                    "guild",
                    self.bot.config.guild_id,
                    {"kind": kind},
                )

    def guild(self):
        guild = self.bot.get_guild(self.bot.config.guild_id)
        return guild if guild and not guild.unavailable else None

    async def post_announcement(self, native_id, *, now=None):
        guild = self.guild()
        if guild is None:
            return "pending"
        now = int(time.time()) if now is None else now
        async with self.db.transaction() as conn:
            row = await conn.execute_fetchall(
                "SELECT a.*,e.title,e.starts,e.state,e.discord_id FROM event_announcements a "
                "JOIN events e ON e.id=a.event_id WHERE a.native_id=?",
                (native_id,),
            )
            if not row:
                return "pending"
            post = row[0]
            if post["status"] != "pending" or post["next_attempt"] > now:
                return post["status"]
            if post["state"] in ("canceled", "done") or post["discord_id"] != native_id:
                await conn.execute(
                    "UPDATE event_announcements SET status='skipped' WHERE native_id=?",
                    (native_id,),
                )
                return "skipped"
            await conn.execute(
                "UPDATE event_announcements SET status='sending',attempts=attempts+1 "
                "WHERE native_id=?",
                (native_id,),
            )
        status, retry_at = "sent", 0
        body = None
        try:
            channel, role = destination(guild, post["channel_id"], post["role_id"])
            title = discord.utils.escape_mentions(discord.utils.escape_markdown(post["title"]))
            tags, allowed = mention_content(role, [])
            starts = post["starts"]
            body = (
                (tags + "\n" if tags else "") + f"📣 **{title}**\nНачало <t:{starts}:F>\n"
                "Для подписки и записи на участие нажми «Интересно» на карточке Discord.\n"
                f"{discord_event_url(guild.id, native_id)}"
            )
            await channel.send(
                body,
                allowed_mentions=allowed,
                nonce=nonce_for("announcement", native_id),
            )
        except (UserError, discord.Forbidden, discord.NotFound) as exc:
            log.warning("Announcement %s pending: %s", native_id, exc)
            status, retry_at = (
                ("pending", now + 300 * 2 ** post["attempts"])
                if post["attempts"] < 4
                else ("failed", 0)
            )
        except (discord.HTTPException, OSError, TimeoutError) as exc:
            log.warning("Unconfirmed announcement %s: %s", native_id, exc)
            status = "uncertain"
        from .failures import FAILURES, annotate

        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE event_announcements SET status=?,next_attempt=? WHERE native_id=?",
                (status, retry_at, native_id),
            )
            if body and status in FAILURES:
                await annotate(conn, "event_announcements", [native_id], body)
        return status

    async def subscription_offsets(self, native_id, *, now=None, member=None):
        now = int(time.time()) if now is None else now
        row = await self.db.one(
            GROUP_REMINDERS.format(upcoming=UPCOMING["discord"] + " AND e.discord_id=?"),
            ("discord", now, 2**62, native_id),
        )
        if row is None or row["started"]:
            return []
        rules = json.loads(row["group_settings"])
        override = json.loads(row["event_offsets"]) if row["event_offsets"] is not None else None
        if member and await self.event_muted(row["event_id"], native_id, member.id):
            return []
        if not rules:
            settings = await self.settings("discord")
            fallback = await self.db.one("SELECT channel_id FROM announcement_defaults WHERE id=1")
            if not (
                settings["channel_id"] or row["post_channel"] or fallback or override is not None
            ):
                return []
            rules = [settings]
        roles = {role.id for role in member.roles} if member else None
        offsets = set()
        for rule in rules:
            role = rule["role_id"] or self.bot.config.event_role_id
            if rule["send_dm"] and role and (roles is None or role in roles):
                offsets.update(override if override is not None else rule["offsets"])
        joined = None
        if member:
            interest = await self.db.one(
                "SELECT joined_at FROM interests WHERE event_id=? AND user_id=?",
                (native_id, member.id),
            )
            if not interest:
                return []
            joined = interest["joined_at"]
        return sorted(
            m
            for m in offsets
            if row["due"] - m * 60 > now and subscription_allows(row["due"], m, joined)
        )

    async def event_muted(self, event_id, native_id, user_id):
        return await self.db.one(
            "SELECT 1 FROM muted_event_reminders WHERE native_id=? AND user_id=? "
            "UNION ALL SELECT 1 FROM muted_planner_reminders WHERE event_id=? AND user_id=?",
            (native_id, user_id, event_id, user_id),
        )

    async def dispatch_event_dms(self, guild, kind, row, now, rules):
        # Resolve all matching groups before claiming a delivery: one DM per user and interval.
        by_role = {}
        for rule in rules:
            if not rule["send_dm"]:
                continue
            rid = rule["role_id"] or (self.bot.config.event_role_id if kind == "discord" else None)
            due = due_offsets(rule["offsets"], row["due"], now)
            if rid and rid != guild.id and due:
                closest = min(due)
                by_role[rid] = min(closest, by_role.get(rid, closest))
        if not by_role:
            return
        native = row["native_id"]
        joined = {}
        if native:
            joined = {
                r["user_id"]: r["joined_at"]
                for r in await self.db.rows(
                    "SELECT user_id,joined_at FROM interests WHERE event_id=?", (native,)
                )
            }
            candidates = joined.keys()
        else:
            candidates = set()
            for rid in by_role:
                role = guild.get_role(rid)
                if role:
                    candidates.update(m.id for m in role.members if not m.bot)
        opted_out = {
            r["user_id"]
            for r in await self.db.rows(
                "SELECT user_id FROM muted_planner_reminders WHERE event_id=? UNION "
                "SELECT user_id FROM muted_event_reminders WHERE native_id=?",
                (row["event_id"], native),
            )
        }
        for uid in set(candidates) - opted_out:
            member = guild.get_member(uid)
            roles = by_role
            if member is not None or len(by_role) > 1:
                if member is None:
                    member = await verified_member(guild, uid)
                if member is None or member.bot:
                    continue
                roles = {r.id: by_role[r.id] for r in member.roles if r.id in by_role}
                if not roles:
                    continue
            minutes = min(roles.values())
            if kind == "discord" and not subscription_allows(row["due"], minutes, joined.get(uid)):
                continue
            await self.send_reminder(
                guild,
                kind,
                row,
                minutes,
                None,
                {
                    "user_id": uid,
                    "role_id": None,
                    "audience": [r for r, o in roles.items() if o == minutes],
                },
                now,
                ledger=f"{kind}:dm:{uid}",
            )

    async def process(self, *, now=None, native_ready=True):
        guild = self.guild()
        if guild is None:
            return
        now = int(time.time()) if now is None else now
        if native_ready:
            posts = await self.db.rows(
                "SELECT native_id FROM event_announcements WHERE status='pending' "
                "AND next_attempt<=? ORDER BY next_attempt LIMIT 20",
                (now,),
            )
            for post in posts:
                await self.post_announcement(post["native_id"], now=now)
        from .adm_notices import route_event, run_due
        from .meetings import refresh_invitations

        await refresh_invitations(self.db, guild)
        await run_due(self.db, guild, now)
        fallback = await self.db.one("SELECT channel_id FROM announcement_defaults WHERE id=1")
        group_max = {
            r["kind"]: r["minutes"]
            for r in await self.db.rows(
                "SELECT r.kind,max(j.value) AS minutes FROM group_event_reminders r "
                "JOIN groups g ON g.id=r.group_id AND g.archived=0, json_each(r.offsets) j "
                "GROUP BY r.kind"
            )
        }
        event_max = await self.db.one(
            "SELECT coalesce(max(j.value),0) AS minutes "
            "FROM events e, json_each(e.reminder_offsets) j "
            "WHERE e.archived=0 AND e.starts>? AND e.state IN ('draft','planning','ready')",
            (now,),
        )
        for kind, query in UPCOMING.items():
            if kind == "discord" and not native_ready:
                continue
            settings = await self.settings(kind)
            has_groups = kind in group_max
            horizon = max(
                15 if kind == "internal" else 0,
                max(settings["offsets"], default=0),
                group_max.get(kind, 0),
                event_max["minutes"] if kind in ("discord", "internal") else 0,
            )
            if kind == "task_deadline":
                horizon = MAX_OFFSET
            start_rule = kind in ("discord", "internal")
            if not horizon and not start_rule:
                continue
            cursor = self.cursors.get(kind, (0, 0))
            # Catch starts between polls and during brief disconnects.
            params = (now - 900 if start_rule else now, now + horizon * 60, *cursor)
            if has_groups:
                query = GROUP_REMINDERS.format(upcoming=query)
                params = (kind, *params)
            due_filter = ""
            if kind == "task_deadline":
                due_filter = (
                    " AND EXISTS (SELECT 1 FROM json_each(json_extract(config,'$.offsets')) "
                    "WHERE due-60*value<=?)"
                )
                params = (*params, now)
            rows = await self.db.rows(
                f"SELECT * FROM ({query}) WHERE (due,subject_id)>(?,?){due_filter} "
                "ORDER BY due,subject_id LIMIT 250",
                params,
            )
            self.cursors[kind] = (
                (rows[-1]["due"], rows[-1]["subject_id"]) if len(rows) == 250 else (0, 0)
            )
            for row in rows:
                if start_rule and (
                    (row["started"] and now < row["due"])
                    or (row["end_time"] is not None and row["end_time"] <= now)
                ):
                    continue
                rules = json.loads(row.get("group_settings", "[]"))
                custom = json.loads(row["event_offsets"]) if row.get("event_offsets") else None
                if (row.get("side") == "ADM" or row.get("invited")) and kind in (
                    "internal",
                    "event_deadline",
                ):
                    offsets = (
                        custom
                        if custom is not None
                        else (
                            {m for r in rules for m in r["offsets"]}
                            if rules
                            else settings["offsets"]
                        )
                    )
                    if row.get("invited") and custom is None and not rules and not offsets:
                        offsets = [15]
                    times = due_offsets(offsets, row["due"], now)
                    if times:
                        try:
                            if await route_event(self.db, guild, row, kind, min(times)):
                                continue
                        except UserError as exc:
                            log.warning("ADM event notification deferred: %s", exc)
                            continue
                if rules:
                    if custom is not None:
                        rules = [rule | {"offsets": custom} for rule in rules]
                    await self.send_group_reminders(guild, kind, row, now, rules)
                    await self.dispatch_event_dms(guild, kind, row, now, rules)
                    continue
                active = settings if custom is None else settings | {"offsets": custom}
                if kind == "task_deadline":
                    if not row["config"]:
                        continue
                    active = json.loads(row["config"])
                channel_id = active["channel_id"]
                if kind == "discord":
                    channel_id = (
                        channel_id or row["post_channel"] or (fallback or {}).get("channel_id")
                    )
                due = due_offsets(active["offsets"], row["due"], now)
                if not due:
                    continue
                minutes = min(due)
                if channel_id:
                    await self.send_reminder(guild, kind, row, minutes, channel_id, active, now)
                if kind in EVENT_REMINDERS and (channel_id or custom is not None):
                    await self.dispatch_event_dms(guild, kind, row, now, [active])
                if kind == "task_deadline":
                    users = active.get("users", []) or (
                        [active["user_id"]] if active.get("user_id") else []
                    )
                    for uid in set(users) & set(audience_ids(guild, row)):
                        await self.send_reminder(
                            guild,
                            kind,
                            row,
                            minutes,
                            None,
                            active | {"user_id": uid},
                            now,
                            ledger=f"{kind}:dm:{uid}",
                        )

    async def send_group_reminders(self, guild, kind, row, now, rules):
        channels = {}
        for rule in rules:
            due = due_offsets(rule["offsets"], row["due"], now)
            if not due:
                continue
            channel = rule["channel_id"]
            minutes = min(due)
            # If groups share a channel, the closest due interval wins. Ties use group ID order.
            if channel not in channels or minutes < channels[channel][0]:
                channels[channel] = (minutes, rule)
        for channel, (minutes, rule) in channels.items():
            await self.send_reminder(
                guild,
                kind,
                row,
                minutes,
                channel,
                rule,
                now,
                ledger=f"{kind}:group-channel:{channel}",
            )

    async def send_event_dm(self, guild, kind, row, settings, key):
        uid = settings["user_id"]
        member = await verified_member(guild, uid)
        native = row["native_id"]
        subscribed = not native or await self.db.one(
            "SELECT i.joined_at FROM interests i JOIN role_events r ON r.id=i.event_id "
            "WHERE i.event_id=? AND i.user_id=? AND (r.status='scheduled' OR "
            "(? AND r.status='active'))",
            (native, uid, kind == "event_deadline" or key[-1] == 0),
        )
        if (
            native
            and kind == "discord"
            and subscribed
            and not subscription_allows(row["due"], key[-1], subscribed["joined_at"])
        ):
            return False
        muted = await self.event_muted(row["event_id"], native, uid)
        allowed = member and any(r.id in settings["audience"] for r in member.roles)
        due_field = "deadline" if kind == "event_deadline" else "starts"
        active = await self.db.one(
            f"SELECT 1 FROM events WHERE id=? AND archived=0 AND {due_field}=? "
            "AND state NOT IN ('canceled','done') AND discord_id IS ?",
            (row["event_id"], row["due"], native),
        )
        if not (subscribed and allowed and active) or muted:
            return False
        if native:
            from .reputation import event_access

            mode = await event_access(self.db, uid, row["event_id"])
            if mode not in ("open", "warn"):
                return False
        from .community_ui import entry_view

        private = row.get("side") == "ADM" and not staff(
            guild, member, self.bot.config.organizer_role_id
        )
        content = event_notice(guild.id, kind, row, private, key[-1])
        await member.send(
            dm_text(
                content + "\nКнопкой можно отключить и снова включить напоминания об этом событии."
            ),
            view=entry_view(row["event_id"], ("mute_reminders", "Отключить напоминания")),
            nonce=nonce_for(*key),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    async def send_reminder(
        self, guild, kind, row, minutes, channel_id, settings, now, *, ledger=None
    ):
        key = (ledger or kind, row["subject_id"], row["due"], minutes)
        async with self.db.transaction() as conn:
            if kind in EVENT_REMINDERS and not await fetch_one(
                conn,
                "SELECT 1 FROM events WHERE id=? AND archived=0 "
                "AND state NOT IN ('done','canceled')",
                (row["event_id"],),
            ):
                return
            claim = await conn.execute(
                "INSERT INTO reminder_deliveries(kind,subject_id,due,minutes,status)"
                " VALUES(?,?,?,?,'sending') ON CONFLICT(kind,subject_id,due,minutes) "
                "DO UPDATE SET status='sending',attempts=attempts+1 "
                "WHERE status='pending' AND retry_at<=? AND attempts<4",
                (*key, now),
            )
            if not claim.rowcount:
                return

            attempts = (
                await conn.execute_fetchall(
                    "SELECT attempts FROM reminder_deliveries WHERE kind=? AND subject_id=? "
                    "AND due=? AND minutes=?",
                    key,
                )
            )[0][0]
        role_id = settings["role_id"] or (
            self.bot.config.event_role_id if kind == "discord" else None
        )
        user_ids = {settings["user_id"]} if settings["user_id"] else set()
        if kind == "task_deadline" and not role_id and not user_ids:
            user_ids.update(audience_ids(guild, row))
            if row["creator_id"]:
                user_ids.add(row["creator_id"])

        status, retry_at = "sent", 0
        try:
            if not channel_id:
                if kind in EVENT_REMINDERS:
                    if not await self.send_event_dm(guild, kind, row, settings, key):
                        await self.db.write(
                            "DELETE FROM reminder_deliveries WHERE kind=? AND subject_id=? "
                            "AND due=? AND minutes=? AND status='sending'",
                            key,
                        )
                        return
                else:
                    from .notice_cards import task_notice
                    from .task_dm import task_link

                    task = await self.bot.planner.task(row["subject_id"])
                    member = await verified_member(guild, settings["user_id"])
                    if (
                        not task
                        or not member
                        or not assigned_member(task, member)
                        or task["deadline"] != row["due"]
                        or not active_task(task)
                    ):
                        raise UserError("Для напоминания в ЛС нужен текущий ответственный.")
                    from .access import staff

                    await member.send(
                        dm_text("🔔 Напоминание о сроке задачи"),
                        embed=task_notice(
                            task,
                            show_context=task["side"] == "MEM"
                            or staff(guild, member, self.bot.config.organizer_role_id),
                        ),
                        view=await task_link(self.bot, task["id"], member.id),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                await self.db.write(
                    "UPDATE reminder_deliveries SET status='sent' "
                    "WHERE kind=? AND subject_id=? AND due=? AND minutes=?",
                    key,
                )
                return
            resolve = event_destination if kind in EVENT_REMINDERS else destination
            channel, role = resolve(guild, channel_id, role_id)
            private = row.get("side") == "ADM" and not staff_channel(
                guild, channel, self.bot.config.organizer_role_id
            )
            if private and kind == "task_deadline":
                raise UserError("Для напоминаний ADM нужен закрытый канал организаторов.")
            users = []
            for user_id in sorted(user_ids):
                member = guild.get_member(user_id)
                if member and not member.bot and channel.permissions_for(member).view_channel:
                    users.append(member)
            tags, allowed = mention_content(role, users)
            content = event_notice(guild.id, kind, row, private, minutes)
            details = {}
            if kind == "task_deadline":
                from .notice_cards import task_notice

                task = await self.bot.planner.task(row["subject_id"])
                if not task or task["deadline"] != row["due"] or not active_task(task):
                    raise UserError("Дедлайн задачи уже изменился.")
                content = f"🔔 Срок задачи · <t:{row['due']}:R>"
                details["embed"] = task_notice(task, show_context=True)
            elif row.get("side") == "ADM" and not private:
                from .notice_cards import meeting_notice

                event = await self.bot.planner.event(row["event_id"])
                if event and not event["project"] and event["state"] not in ("done", "canceled"):
                    details["embed"] = meeting_notice(event)
            await channel.send(
                f"{tags}\n{content}" if tags else content,
                allowed_mentions=allowed,
                nonce=nonce_for(*key),
                **details,
            )
        except (UserError, discord.Forbidden, discord.NotFound) as exc:
            log.warning("Reminder %s pending: %s", key, exc)
            status, retry_at = (
                ("pending", now + 300 * 2**attempts) if attempts < 4 else ("failed", 0)
            )
        except (discord.HTTPException, OSError, TimeoutError) as exc:
            log.warning("Unconfirmed reminder %s: %s", key, exc)
            status = "uncertain"
        from .failures import FAILURES, annotate
        from .failures import destination as alert_destination

        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE reminder_deliveries SET status=?,retry_at=? "
                "WHERE kind=? AND subject_id=? AND due=? AND minutes=?",
                (status, retry_at, *key),
            )
            if status in FAILURES:
                target = (
                    alert_destination("channel", channel_id)
                    if channel_id
                    else alert_destination("dm", settings.get("user_id"))
                )
                body = event_notice(guild.id, kind, row, False, minutes)
                if role_id and channel_id:
                    body = f"<@&{role_id}> · {body}"
                await annotate(conn, "reminder_deliveries", key, body, target)
