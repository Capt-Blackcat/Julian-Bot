"""Explicit destinations and persisted delivery for posts and reminders."""

import json
import logging
import time
from hashlib import blake2s

import discord

from .access import staff_channel
from .domain import EVENT_SIDE, UserError, assignee_ids, fetch_one, record_change
from .reminder_intervals import normalize_offsets, parse_offsets


def event_offsets(text, unit="мин"):
    try:
        return parse_offsets(text, unit)
    except ValueError as exc:
        raise UserError(str(exc)) from exc


def checked_offsets(offsets):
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
        SELECT e.id AS event_id,e.discord_id AS subject_id,e.title,e.starts AS due,
               a.channel_id AS post_channel,e.reminder_offsets AS event_offsets
        FROM events e JOIN role_events r ON r.id=e.discord_id
        LEFT JOIN event_announcements a ON a.native_id=e.discord_id
        WHERE e.archived=0 AND e.state IN ('draft','planning','ready') AND r.status='scheduled'
          AND e.starts>? AND e.starts<=?
    """,
    "internal": f"""
        SELECT {EVENT_SIDE} AS side,id AS event_id,id AS subject_id,title,starts AS due,
               e.reminder_offsets AS event_offsets
        FROM events e
        WHERE archived=0 AND discord_id IS NULL AND state IN ('draft','planning','ready')
          AND starts>? AND starts<=?
    """,
    "event_deadline": f"""
        SELECT {EVENT_SIDE} AS side,id AS event_id,id AS subject_id,title,deadline AS due
        FROM events e
        WHERE archived=0 AND state NOT IN ('done','canceled')
          AND deadline>? AND deadline<=?
    """,
    "task_deadline": f"""
        SELECT {EVENT_SIDE} AS side,t.id AS subject_id,t.title,t.deadline AS due,t.creator_id,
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
            'channel_id', channel_id, 'offsets', json(offsets), 'role_id', role_id, 'user_id', NULL
        )) FROM (
            SELECT r.channel_id,r.offsets,r.role_id FROM event_groups m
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
            offsets = checked_offsets(offsets)
            if kind == "discord" and not event_role:
                raise UserError("Сначала настрой роль участия на шаге «Роли».")
            role_id = event_role if kind == "discord" else role_id
            channel, _ = destination(guild, channel_id, role_id, actor=actor)
            if group["side"] == "ADM" and not staff_channel(guild, channel, organizer_role):
                raise UserError("Укажи закрытый канал организаторов для группы ADM.")
            await conn.execute(
                "INSERT INTO group_event_reminders VALUES(?,?,?,?,?) "
                "ON CONFLICT(group_id,kind) DO UPDATE SET channel_id=excluded.channel_id, "
                "offsets=excluded.offsets,role_id=excluded.role_id",
                (
                    group_id,
                    kind,
                    channel_id,
                    json.dumps(sorted(set(offsets))),
                    None if kind == "discord" else role_id,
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


def destination(guild, channel_id, role_id=None, *, actor=None):
    channel = guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel) or channel.type not in TEXT_CHANNEL_TYPES:
        raise UserError("Выбери текстовый канал.")
    if actor is not None:
        access = channel.permissions_for(actor)
        if not access.view_channel or not access.send_messages:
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


def discord_event_url(guild_id, native_id):
    return f"https://discord.com/events/{guild_id}/{native_id}"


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
        )

    async def configure(self, kind, offsets, *, channel_id, role_id=None, user_id=None):
        if kind not in REMINDER_TYPES:
            raise UserError("Выбери тип напоминания.")
        offsets = checked_offsets(offsets)
        if kind == "discord":
            role_id = user_id = None
        elif channel_id is None:
            raise UserError("Выбери канал для напоминаний.")
        await self.db.write(
            "INSERT INTO reminder_settings(kind,channel_id,offsets,role_id,user_id) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(kind) DO UPDATE SET channel_id=excluded.channel_id,"
            "offsets=excluded.offsets,role_id=excluded.role_id,user_id=excluded.user_id",
            (kind, channel_id, json.dumps(sorted(set(offsets))), role_id, user_id),
        )

    async def disable(self, kind):
        if kind == "discord":
            raise UserError("Напоминания о событиях Discord всегда включены.")
        await self.db.write("DELETE FROM reminder_settings WHERE kind=?", (kind,))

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
        try:
            channel, role = destination(guild, post["channel_id"], post["role_id"])
            title = discord.utils.escape_mentions(discord.utils.escape_markdown(post["title"]))
            tags, allowed = mention_content(role, [])
            starts = post["starts"]
            await channel.send(
                f"{tags}\n📣 **{title}**\nНачало <t:{starts}:F>\n"
                f"{discord_event_url(guild.id, native_id)}",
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
        await self.db.write(
            "UPDATE event_announcements SET status=?,next_attempt=? WHERE native_id=?",
            (status, retry_at, native_id),
        )
        return status

    async def subscription_offsets(self, native_id, *, now=None):
        now = int(time.time()) if now is None else now
        row = await self.db.one(
            GROUP_REMINDERS.format(upcoming=UPCOMING["discord"] + " AND e.discord_id=?"),
            ("discord", now, 2**62, native_id),
        )
        if row is None:
            return []
        rules = json.loads(row["group_settings"])
        override = json.loads(row["event_offsets"]) if row["event_offsets"] is not None else None
        if rules:
            offsets = override or [minute for rule in rules for minute in rule["offsets"]]
        else:
            settings = await self.settings("discord")
            fallback = await self.db.one("SELECT channel_id FROM announcement_defaults WHERE id=1")
            if not (settings["channel_id"] or row["post_channel"] or fallback or override):
                return []
            offsets = override or settings["offsets"]
        return sorted({minute for minute in offsets if row["due"] - minute * 60 > now})

    async def dispatch_event_dm(self, guild, row, minutes, settings, now):
        for recipient in await self.db.rows(
            "SELECT user_id FROM interests WHERE event_id=? AND NOT EXISTS "
            "(SELECT 1 FROM muted_event_reminders m WHERE m.native_id=interests.event_id AND "
            "m.user_id=interests.user_id) ORDER BY user_id",
            (row["subject_id"],),
        ):
            user_id = recipient["user_id"]
            await self.send_reminder(
                guild,
                "discord",
                row,
                minutes,
                None,
                settings | {"user_id": user_id},
                now,
                ledger=f"discord:dm:{user_id}",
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
            if kind == "discord" and (not native_ready or not self.bot.config.event_role_id):
                continue
            settings = await self.settings(kind)
            has_groups = kind in group_max
            horizon = max(
                max(settings["offsets"], default=0),
                group_max.get(kind, 0),
                event_max["minutes"] if kind in ("discord", "internal") else 0,
            )
            if kind == "task_deadline":
                horizon = max(REMINDER_OFFSETS)
            if not horizon:
                continue
            cursor = self.cursors.get(kind, (0, 0))
            params = (now, now + horizon * 60, *cursor)
            if has_groups:
                query = GROUP_REMINDERS.format(upcoming=query)
                params = (kind, *params)
            rows = await self.db.rows(
                f"SELECT * FROM ({query}) WHERE (due,subject_id)>(?,?) "
                "ORDER BY due,subject_id LIMIT 250",
                params,
            )
            self.cursors[kind] = (
                (rows[-1]["due"], rows[-1]["subject_id"]) if len(rows) == 250 else (0, 0)
            )
            for row in rows:
                rules = json.loads(row.get("group_settings", "[]"))
                custom = json.loads(row["event_offsets"]) if row.get("event_offsets") else None
                if rules:
                    if custom is not None:
                        rules = [rule | {"offsets": custom} for rule in rules]
                    if kind == "discord":
                        due = [
                            o
                            for rule in rules
                            for o in rule["offsets"]
                            if row["due"] - o * 60 <= now
                        ]
                        if due:
                            await self.dispatch_event_dm(guild, row, min(due), settings, now)
                    await self.send_group_reminders(guild, kind, row, now, rules)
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
                due = [o for o in active["offsets"] if row["due"] - o * 60 <= now]
                if not due:
                    continue
                minutes = min(due)
                if channel_id:
                    await self.send_reminder(guild, kind, row, minutes, channel_id, active, now)
                if kind == "discord" and (channel_id or custom is not None):
                    await self.dispatch_event_dm(guild, row, minutes, active, now)
                if kind == "task_deadline":
                    users = active.get("users", []) or (
                        [active["user_id"]] if active.get("user_id") else []
                    )
                    for uid in set(users) & set(assignee_ids(row)):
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
            due = [o for o in rule["offsets"] if row["due"] - o * 60 <= now]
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

    async def send_reminder(
        self, guild, kind, row, minutes, channel_id, settings, now, *, ledger=None
    ):
        key = (ledger or kind, row["subject_id"], row["due"], minutes)
        async with self.db.transaction() as conn:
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
        role_id = self.bot.config.event_role_id if kind == "discord" else settings["role_id"]
        user_ids = {settings["user_id"]} if settings["user_id"] else set()
        if kind == "task_deadline" and not role_id and not user_ids:
            user_ids.update(assignee_ids(row))
            if row["creator_id"]:
                user_ids.add(row["creator_id"])

        status, retry_at = "sent", 0
        try:
            if not channel_id:
                from .deliveries import verified_member

                if kind == "discord":
                    uid = settings["user_id"]
                    member = await verified_member(guild, uid)
                    if not member or not await self.db.one(
                        "SELECT 1 FROM interests i JOIN role_events r ON r.id=i.event_id "
                        "JOIN events e ON e.discord_id=r.id AND e.archived=0 "
                        "WHERE i.event_id=? AND i.user_id=? "
                        "AND r.status='scheduled' AND e.starts=?",
                        (row["subject_id"], uid, row["due"]),
                    ):
                        raise UserError("Подписка на событие больше не действует.")
                    title = discord.utils.escape_mentions(
                        discord.utils.escape_markdown(row["title"])
                    )
                    from .community_ui import entry_view

                    await member.send(
                        f"🔔 **{title}** · <t:{row['due']}:F>\n"
                        + discord_event_url(guild.id, row["subject_id"])
                        + "\nКнопка отключает напоминания только об этом событии.",
                        view=entry_view(row["subject_id"], ("mute_event", "Отключить напоминания")),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    await self.db.write(
                        "UPDATE reminder_deliveries SET status='sent' "
                        "WHERE kind=? AND subject_id=? AND due=? AND minutes=?",
                        key,
                    )
                    return
                from .task_dm import task_link

                task = await self.bot.planner.task(row["subject_id"])
                member = await verified_member(guild, settings["user_id"])
                if (
                    not task
                    or not member
                    or member.id not in assignee_ids(task)
                    or task["deadline"] != row["due"]
                    or task["state"] == "done"
                ):
                    raise UserError("Для напоминания в ЛС нужен текущий ответственный.")
                await member.send(
                    f"Дедлайн задачи #{task['id']} · <t:{row['due']}:F>",
                    view=await task_link(self.bot, task["id"], member.id),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                await self.db.write(
                    "UPDATE reminder_deliveries SET status='sent' "
                    "WHERE kind=? AND subject_id=? AND due=? AND minutes=?",
                    key,
                )
                return
            channel, role = destination(guild, channel_id, role_id)
            if row.get("side") == "ADM" and not staff_channel(
                guild, channel, self.bot.config.organizer_role_id
            ):
                raise UserError("Для напоминаний ADM нужен закрытый канал организаторов.")
            users = []
            for user_id in sorted(user_ids):
                member = guild.get_member(user_id)
                if member and not member.bot and channel.permissions_for(member).view_channel:
                    users.append(member)
            tags, allowed = mention_content(role, users)
            title = discord.utils.escape_mentions(discord.utils.escape_markdown(row["title"]))
            url = "\n" + discord_event_url(guild.id, row["subject_id"]) if kind == "discord" else ""
            due = row["due"]
            content = f"🔔 {REMINDER_TYPES[kind]} · **{title}**\n<t:{due}:F> (<t:{due}:R>){url}"
            await channel.send(
                f"{tags}\n{content}" if tags else content,
                allowed_mentions=allowed,
                nonce=nonce_for(*key),
            )
        except (UserError, discord.Forbidden, discord.NotFound) as exc:
            log.warning("Reminder %s pending: %s", key, exc)
            status, retry_at = (
                ("pending", now + 300 * 2**attempts) if attempts < 4 else ("failed", 0)
            )
        except (discord.HTTPException, OSError, TimeoutError) as exc:
            log.warning("Unconfirmed reminder %s: %s", key, exc)
            status = "uncertain"
        await self.db.write(
            "UPDATE reminder_deliveries SET status=?,retry_at=? "
            "WHERE kind=? AND subject_id=? AND due=? AND minutes=?",
            (status, retry_at, *key),
        )
