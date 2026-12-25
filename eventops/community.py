import json
import logging
import time
from datetime import UTC, datetime

import discord

from .access import staff
from .access import staff_channel as private_log
from .attendance import reputation_name, reputation_text
from .bot_feedback import dm_text
from .community_db import enqueue
from .domain import UserError, clean_entry, fetch_one
from .profiles import Profiles
from .reminder_intervals import reminder_timing
from .ui import escaped

log = logging.getLogger(__name__)
NO_PINGS = discord.AllowedMentions.none()
FEEDBACK_LABELS = ("Общая", "Техника", "Сюжет", "Маппинг", "Организация")
REVIEW_COMMENT_LIMIT = 900
JOB_BATCH = 30


def grant_notice(reputation, offsets):
    emoji, status = reputation_name(reputation).split(" ", 1)
    summary = (
        f"Роль участника выдана. {emoji} Репутация: {status.lower()} · "
        f"баланс {reputation['score']} · неявок {reputation['strikes']}."
    )
    reminder = (
        f"{reminder_timing(offsets).capitalize()} вас уведомят о начале события повторно, "
        "все изменения также будут сообщены."
        if offsets
        else "Об изменениях события сообщим отдельно."
    )
    return (
        f"{summary}\n\n{reminder} Пожалуйста, приходите вовремя, будем ждать на ивенте. "
        "С любыми вопросами можете обратиться в чат."
    )


class DeliveryDelay(Exception):
    """A preflight failure. No Discord operation has been attempted."""


def postable_channel(channel, member, *, sending=False):
    if not isinstance(channel, discord.TextChannel | discord.Thread):
        return False
    perms = channel.permissions_for(member)
    if not perms.view_channel:
        return False
    if sending:
        if isinstance(channel, discord.Thread):
            return perms.send_messages_in_threads
        return perms.send_messages
    return channel.type != discord.ChannelType.private_thread


def forum_tag(channel, value):
    if not isinstance(channel, discord.ForumChannel):
        if value:
            raise UserError("Тег обсуждения нужен только для форума.")
        return None
    match = None
    if value:
        value = value.strip().casefold()
        match = next(
            (
                tag
                for tag in channel.available_tags
                if str(tag.id) == value or tag.name.casefold() == value
            ),
            None,
        )
        if not match:
            raise UserError("Тег форума не найден. Укажи его точное название или ID.")
    if channel.flags.require_tag and not match:
        raise UserError("Выбранный форум требует тег. Укажи тег для новых обсуждений.")
    return match


def review_scores(encoded):
    scores = json.loads(encoded)
    if isinstance(scores, dict):
        return scores
    return dict(zip(FEEDBACK_LABELS, scores, strict=True))


async def freeze_questions(conn, event_id):
    await conn.execute(
        "INSERT OR IGNORE INTO review_forms(event_id,criteria) "
        "SELECT ?,review_criteria FROM instance WHERE id=1",
        (event_id,),
    )
    row = await fetch_one(conn, "SELECT criteria FROM review_forms WHERE event_id=?", (event_id,))
    return json.loads(row["criteria"])


async def review_questions(db, event_id):
    async with db.transaction() as conn:
        return await freeze_questions(conn, event_id)


def validate_review(criteria, ratings, comment, required):
    comment = clean_entry(comment, REVIEW_COMMENT_LIMIT, "Комментарий", optional=True)
    if len(ratings) != len(criteria) or any(
        type(rate) is not int or rate not in range(1, 6) for rate in ratings
    ):
        raise UserError("Выбери по одной оценке от 1 до 5 в каждом пункте.")
    if (required or not criteria) and not comment:
        raise UserError("Добавь комментарий.")
    return comment


def feedback_embed(title, entry, *, internal):
    user_id = entry["user_id"]
    identity = f"<@{user_id}>" if internal or not entry["anonymous"] else "Аноним"
    if internal:
        mode = "анонимно в обсуждении" if entry["anonymous"] else "с именем в обсуждении"
        identity += f" · ID {user_id} · {mode}"
    lines = [
        f"**{escaped(label)}** · {stars}/5"
        for label, stars in review_scores(entry["ratings"]).items()
    ]
    embed = discord.Embed(
        title=title[:256] if internal else None,
        description="\n".join([identity, *lines]),
        color=0xA878FF,
    )
    if entry["comment"]:
        comment = escaped(entry["comment"])
        embed.description += f"\n\n**Комментарий**\n{comment}"
    return embed


class Community:
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.attendance = bot.roles.attendance
        self.profiles = Profiles(self.db, self.attendance, bot.config.timezone)

    async def settings(self):
        return await self.db.one("SELECT * FROM settings WHERE id=1")

    def restriction_role(self, guild, role_id, *, reserved=None):
        if reserved is None:
            reserved = (self.bot.config.event_role_id, self.bot.config.organizer_role_id)
        role = guild.get_role(role_id)
        if (
            not role
            or role.id in getattr(self.bot, "protected_role_ids", ())
            or role.id in (guild.id, getattr(self.bot.config, "setup_role_id", None), *reserved)
            or role.managed
            or role.permissions.value
            or role >= guild.me.top_role
            or not guild.me.guild_permissions.manage_roles
        ):
            raise UserError(
                "Выбери отдельную роль без серверных разрешений и поставь её ниже Julian. "
                "У Julian должно быть право «Управлять ролями»."
            )
        return role

    async def configure(self, guild, role_id, review, history, denied, tag):
        if await self.db.one("SELECT 1 FROM factions WHERE role_id=?", (role_id,)):
            raise UserError("Для ограничений нужна отдельная роль, не принадлежащая фракции.")
        self.restriction_role(guild, role_id)
        if not isinstance(review, discord.TextChannel | discord.ForumChannel):
            raise UserError("Для отзывов выбери форум или текстовый канал.")
        if review.id == history.id or not private_log(
            guild, history, self.bot.config.organizer_role_id
        ):
            raise UserError("Выбери отдельный закрытый лог, доступный организаторам и Julian.")
        if denied and denied.id == history.id:
            raise UserError("Выбери отдельный канал для подсказок о роли.")
        picked_tag = forum_tag(review, tag)
        perms = review.permissions_for(guild.me)
        can_create = (
            perms.send_messages
            if isinstance(review, discord.ForumChannel)
            else (perms.create_public_threads)
        )
        if not (perms.view_channel and can_create and perms.send_messages_in_threads):
            raise UserError("Дай Julian доступ к каналу и право создавать ветки и писать в них.")
        async with self.db.transaction() as conn:
            await conn.execute(
                "INSERT INTO settings(id,restriction_role,feedback_channel,feedback_log,"
                "denied_channel,forum_tag) VALUES(1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "restriction_role=excluded.restriction_role,feedback_channel=excluded.feedback_channel,"
                "feedback_log=excluded.feedback_log,denied_channel=excluded.denied_channel,"
                "forum_tag=excluded.forum_tag",
                (
                    role_id,
                    review.id,
                    history.id,
                    denied.id if denied else None,
                    picked_tag.id if picked_tag else None,
                ),
            )
            await conn.execute(
                "UPDATE instance SET restriction_role_id=?,denied_channel_id=?, "
                "revision=revision+1 WHERE id=1",
                (role_id, denied.id if denied else None),
            )
        await self.db.write(
            "UPDATE jobs SET retry_at=0,attempts=0,status='queued' "
            "WHERE status IN ('queued','blocked') "
            "AND kind IN ('review_setup','review_dm','review_log','review_post')"
        )

    async def member(self, guild, user_id):
        if user_id is None:
            return None
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return None
        return member if not member.bot else None

    async def sync_restriction_roles(self, guild, now):
        settings = await self.settings()
        instance = await self.db.one("SELECT restriction_role_id FROM instance WHERE id=1")
        configured = instance["restriction_role_id"] or (
            settings["restriction_role"] if settings else None
        )
        role = None
        if configured:
            try:
                role = self.restriction_role(guild, configured)
            except UserError as exc:
                log.warning("Restriction role unavailable: %s", exc)
        rows = await self.db.rows(
            "SELECT user_id,blocked_until,applied_role,venue_restricted FROM reputation "
            "WHERE blocked_until>? OR venue_restricted=1 OR applied_role IS NOT NULL",
            (now,),
        )
        for row in rows:
            try:
                # The member intent updates this cache on joins and leaves.
                member = guild.get_member(row["user_id"])
                if not member or member.bot:
                    continue
                assigned = row["applied_role"]
                restricted = row["venue_restricted"] or (
                    row["blocked_until"] and row["blocked_until"] > now
                )
                wanted = configured if restricted else None
                if wanted and not role:
                    continue
                held = {item.id for item in member.roles}
                previous = guild.get_role(assigned) if assigned and assigned != wanted else None
                if previous and assigned in held:
                    await member.remove_roles(previous, reason="Julian: ограничение завершилось")
                if wanted and wanted not in held:
                    # Record intent first so a crash after the API call can't orphan the role.
                    await self.db.write(
                        "UPDATE reputation SET applied_role=? WHERE user_id=?",
                        (wanted, member.id),
                    )
                    await member.add_roles(role, reason="Julian: ограничение участия")
                elif assigned != wanted:
                    await self.db.write(
                        "UPDATE reputation SET applied_role=? WHERE user_id=?",
                        (wanted, member.id),
                    )
            except discord.HTTPException as exc:
                log.warning("Could not update restriction role for %s: %s", row["user_id"], exc)

        from .voice_access import sync_voice_access

        if configured and role is None:
            self.voice_access_issue = "Настроенная роль нарушителя недоступна Julian."
        else:
            await sync_voice_access(self, guild, role, rows, now)

    async def feedback(self, event_id, user_id, anonymous, ratings, comment, *, revision=None):
        async with self.db.transaction() as conn:
            valid = await fetch_one(
                conn,
                "SELECT c.feedback_thread,c.closed_at,i.feedback_days,"
                "coalesce(f.comment_required,0) AS required FROM event_closures c "
                "JOIN instance i ON i.id=1 LEFT JOIN feedback_config f ON f.event_id=c.event_id "
                "WHERE c.event_id=? AND EXISTS(SELECT 1 FROM attendance a "
                "WHERE a.event_id=c.event_id AND a.user_id=? AND a.status='present')",
                (event_id, user_id),
            )
            if not valid or not valid["feedback_thread"]:
                raise UserError("Форма доступна только участникам этого события.")
            if (
                not valid["closed_at"]
                or valid["closed_at"] + valid["feedback_days"] * 86400 <= time.time()
            ):
                raise UserError("Срок приёма отзывов истёк.")
            criteria = await freeze_questions(conn, event_id)
            comment = validate_review(criteria, ratings, comment, valid["required"])
            old = await fetch_one(
                conn, "SELECT * FROM feedback WHERE event_id=? AND user_id=?", (event_id, user_id)
            )
            if old and revision is None:
                raise UserError("Твой отзыв об этом событии уже принят.")
            if revision is not None and (not old or old["revision"] != revision):
                raise UserError("Отзыв изменился. Открой свежую форму.")
            values = (
                int(anonymous),
                json.dumps(dict(zip(criteria, ratings, strict=True)), ensure_ascii=False),
                comment,
            )
            if old:
                if (int(anonymous), dict(zip(criteria, ratings, strict=True)), comment) == (
                    old["anonymous"],
                    review_scores(old["ratings"]),
                    old["comment"],
                ):
                    return
                feedback_id, version = old["id"], revision + 1
                await conn.execute(
                    "UPDATE feedback SET anonymous=?,ratings=?,comment=?,revision=? WHERE id=?",
                    (*values, version, feedback_id),
                )
                previous = {k: old[k] for k in ("anonymous", "ratings", "comment")}
                key = f"review-log:{feedback_id}:{version}"
            else:
                cur = await conn.execute(
                    "INSERT INTO feedback(event_id,user_id,anonymous,ratings,comment) "
                    "VALUES(?,?,?,?,?)",
                    (event_id, user_id, *values),
                )
                feedback_id, version, previous = cur.lastrowid, 1, None
                key = f"review-log:{feedback_id}"
            await enqueue(
                conn, key, "review_log", feedback_id, user_id, version=version, before=previous
            )

    async def review_info(self, event_id):
        return await self.db.one(
            "SELECT c.*,(SELECT count(*) FROM feedback f "
            "WHERE f.event_id=c.event_id) AS count, "
            "(SELECT count(*) FROM feedback f WHERE f.event_id=c.event_id "
            "AND f.posted_version>0) AS posted, "
            "(SELECT count(*) FROM jobs j WHERE j.subject_id=c.event_id "
            "AND j.kind='review_dm' AND j.status='sent') AS invited, "
            "(SELECT count(*) FROM jobs j WHERE j.subject_id=c.event_id "
            "AND j.kind='review_dm' AND j.status='closed_dm') AS closed_dm, "
            "(SELECT status FROM jobs j WHERE j.key='review-setup:' || c.event_id) "
            "AS status "
            "FROM event_closures c WHERE c.event_id=?",
            (event_id,),
        )

    async def process_tasks(self, guild):
        from .access import verified_member
        from .notice_cards import task_notice
        from .task_dm import task_link

        jobs = await self.db.rows(
            "SELECT * FROM task_assignment_dm WHERE status='queued' ORDER BY id LIMIT ?",
            (JOB_BATCH,),
        )
        for job in jobs:
            async with self.db.transaction() as conn:
                cur = await conn.execute(
                    "UPDATE task_assignment_dm SET status='sending' WHERE id=? AND status='queued'",
                    (job["id"],),
                )
                if not cur.rowcount:
                    continue
            status = "skipped"
            notice = None
            try:
                task = await self.bot.planner.task(job["task_id"])
                from .domain import active_task, assigned_member

                if task and active_task(task):
                    member = await verified_member(guild, job["user_id"])
                    if member and assigned_member(task, member):
                        actor = job["actor_id"]
                        visible_event = task["side"] == "MEM" or staff(
                            guild, member, self.bot.config.organizer_role_id
                        )
                        notice = task_notice(
                            task,
                            show_context=visible_event,
                            assigner=f"<@{actor}>" if actor else "Julian",
                        )
                        await member.send(
                            content=dm_text("📋 Тебе назначили задачу"),
                            embed=notice,
                            view=await task_link(self.bot, task["id"], member.id),
                            allowed_mentions=NO_PINGS,
                        )
                        status = "sent"
            except discord.Forbidden:
                status = "closed_dm"
            except discord.NotFound:
                status = "skipped"
            except discord.HTTPException as exc:
                status = "uncertain"
                log.warning("Task assignment DM %s: %s", job["id"], exc)
            from .failures import FAILURES, annotate, preview

            async with self.db.transaction() as conn:
                await conn.execute(
                    "UPDATE task_assignment_dm SET status=? WHERE id=?", (status, job["id"])
                )
                if notice and status in FAILURES:
                    await annotate(
                        conn, "task_assignment_dm", [job["id"]], preview(None, {"embed": notice})
                    )

    async def process(self):
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if not guild or guild.unavailable:
            return
        now = int(time.time())
        from .moderation import expire

        await expire(self.db, now)
        if await self.attendance.refresh_expired(now):
            self.bot.roles.requested = True
        await self.sync_restriction_roles(guild, now)
        await self.process_tasks(guild)
        jobs = await self.db.rows(
            "SELECT * FROM jobs WHERE status='queued' AND retry_at<=? ORDER BY id LIMIT ?",
            (now, JOB_BATCH),
        )
        for job in jobs:
            async with self.db.transaction() as conn:
                cur = await conn.execute(
                    "UPDATE jobs SET status='sending',attempts=attempts+1 "
                    "WHERE id=? AND status='queued'",
                    (job["id"],),
                )
                if not cur.rowcount:
                    continue
            retry_at = 0
            try:
                status = await self.deliver(guild, job) or "sent"
            except DeliveryDelay:
                attempts = job.get("attempts", 0)
                status, retry_at = (
                    ("queued", now + 120 * 2**attempts) if attempts < 5 else ("blocked", 0)
                )
            except discord.HTTPException as exc:
                known = exc.status in (400, 403, 404) and job["kind"] in (
                    "review_setup",
                    "review_log",
                    "review_post",
                )
                if known:
                    attempts = job.get("attempts", 0)
                    status, retry_at = (
                        ("queued", now + 300 * 2**attempts) if attempts < 5 else ("blocked", 0)
                    )
                else:
                    status, retry_at = "uncertain", 0
                log.warning("Delivery %s (%s): %s", job["id"], job["kind"], exc)
            except Exception:
                status = "uncertain"
                log.exception("Delivery %s failed (%s)", job["id"], job["kind"])
            if status in ("uncertain", "blocked") and job["kind"] in (
                "review_setup",
                "review_dm",
                "attendance_dm",
                "roll_call",
                "roll_call_dm",
            ):
                status, retry_at = "queued", now + min(3600, 60 * 2 ** min(6, job["attempts"]))
            async with self.db.transaction() as conn:
                await conn.execute(
                    "UPDATE jobs SET status=?,retry_at=? WHERE id=?", (status, retry_at, job["id"])
                )
                if job.get("failure_preview") and status in (
                    "closed_dm",
                    "uncertain",
                    "blocked",
                    "failed",
                    "denied",
                ):
                    from .failures import annotate

                    await annotate(conn, "jobs", [job["id"]], job["failure_preview"])
                if job["kind"] == "share_own":
                    await conn.execute(
                        "UPDATE profile_shares SET status=? WHERE id=?", (status, job["subject_id"])
                    )

    async def deliver(self, guild, job):
        kind, subject = job["kind"], job["subject_id"]
        data = json.loads(job["data"])
        if kind in ("discord_edit_panel", "discord_edit_post"):
            from .event_sync import deliver

            return await deliver(self.bot, guild, job, data)
        if kind in ("reputation_log", "reputation_digest", "reputation_manual_dm"):
            from .reputation import deliver

            return await deliver(self.bot, guild, job, data)
        if kind in ("moderation_dm", "moderation_log", "moderation_legacy"):
            from .moderation import deliver

            return await deliver(self.bot, guild, job, data)
        if kind == "review_setup":
            return await self.open_discussion(guild, subject, job=job)
        if kind in ("review_log", "review_post"):
            return await self.post_feedback(
                guild, subject, internal=kind == "review_log", data=data
            )
        if kind == "roll_call":
            return await self.notify_staff(guild, subject)
        if kind == "share_own":
            from .community_ui import share_profile

            share = await self.db.one("SELECT * FROM profile_shares WHERE id=?", (subject,))
            actor = await self.member(guild, job["user_id"])
            if not share or not actor:
                return "skipped"
            if share["kind"] == "dm":
                target = await self.member(guild, share["target"])
            else:
                target = guild.get_channel_or_thread(share["target"])
                if not postable_channel(target, actor, sending=True):
                    return "denied"
            if not target:
                return "skipped"
            try:
                await share_profile(self, target, share["card_id"])
            except (discord.Forbidden, discord.NotFound):
                return "denied"
            return "sent"
        if kind == "share":
            from .community_ui import share_profile

            requester = await self.member(guild, job["user_id"])
            owner = await self.member(guild, data["owner"])
            channel = guild.get_channel_or_thread(data["channel"])
            if not (
                requester
                and owner
                and postable_channel(channel, requester, sending=True)
                and postable_channel(channel, owner)
            ):
                return "skipped"
            return await share_profile(self, channel, data["card"], requester=requester.id)
        if kind == "debug_attendance":
            from .access import verified_member

            actor = await verified_member(guild, data["actor"])
            if (
                not actor
                or not staff(guild, actor, self.bot.config.organizer_role_id)
                or data["expires"] <= time.time()
            ):
                return "skipped"
        if kind == "roll_call_dm":
            from .access import verified_member

            member = await verified_member(guild, job["user_id"])
            if not member or not staff(guild, member, self.bot.config.organizer_role_id):
                await self.reassign_roll_call(guild, subject, job["user_id"])
                return "skipped"
        else:
            member = await self.member(guild, job["user_id"])
        if not member:
            return "skipped"
        try:
            return await self.send_dm(member, job, data)
        except discord.Forbidden:
            if kind == "interest_dm" and data.get("blocked_until"):
                await self.denied_fallback(guild, member)
            if kind == "roll_call_dm":
                await self.reassign_roll_call(guild, subject, member.id)
            return "closed_dm"

    async def open_discussion(self, guild, event_id, *, job=None):
        closure = await self.review_info(event_id)
        if not closure or not closure["closed_at"] or closure["feedback_thread"]:
            return "skipped"
        if closure["recorded_at"] is None:
            raise DeliveryDelay
        event = await self.bot.planner.event(event_id)
        if not event or event["state"] != "done" or event["side"] != "MEM":
            return "skipped"
        custom = await self.db.one("SELECT * FROM feedback_config WHERE event_id=?", (event_id,))
        if not custom:
            template = await self.db.one("SELECT * FROM feedback_template WHERE id=1")
            if template:
                async with self.db.transaction() as conn:
                    await conn.execute(
                        "INSERT OR IGNORE INTO feedback_config(event_id,channel,history,tag,"
                        "anonymous,comment_required,approved_by,topic) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            event_id,
                            template["channel"],
                            template["history"],
                            template["tag"],
                            template["anonymous"],
                            template["comment_required"],
                            closure["recorded_by"],
                            template["topic"],
                        ),
                    )
                custom = await self.db.one(
                    "SELECT * FROM feedback_config WHERE event_id=?", (event_id,)
                )
        settings = await self.settings()
        if not custom and not settings:
            raise DeliveryDelay
        await review_questions(self.db, event_id)
        public = custom["channel"] if custom else settings["feedback_channel"]
        private = custom["history"] if custom else settings["feedback_log"]
        tag_id = custom["tag"] if custom else settings["forum_tag"]
        channel = guild.get_channel(public)
        if private and not private_log(
            guild, guild.get_channel(private), self.bot.config.organizer_role_id
        ):
            raise DeliveryDelay
        if not private and not await self.feedback_moderator(guild, closure, custom):
            raise DeliveryDelay
        name = event["title"][:100]
        intro = f"Здесь появятся ответы участников. · Julian #{event_id}"
        thread = None
        if not isinstance(channel, (discord.ForumChannel, discord.TextChannel)):
            raise DeliveryDelay
        if job and job.get("started_at"):
            # A crash can happen between Discord creating the thread and the SQLite receipt.
            async def candidates():
                for t in channel.threads:
                    yield t
                async for t in channel.archived_threads(limit=None):
                    if (
                        t.archive_timestamp
                        and t.archive_timestamp.timestamp() < job["started_at"] - 5
                    ):
                        break
                    yield t

            async for t in candidates():
                if (
                    t.owner_id != guild.me.id
                    or t.name != name
                    or t.created_at.timestamp() < job["started_at"] - 5
                ):
                    continue
                if isinstance(channel, discord.ForumChannel):
                    starter = await t.fetch_message(t.id)
                    if starter.content != intro:
                        continue
                thread = t
                break
        if job and not thread:
            await self.db.write(
                "UPDATE jobs SET started_at=coalesce(started_at,unixepoch()) WHERE id=?",
                (job["id"],),
            )
        if not thread and isinstance(channel, discord.ForumChannel):
            try:
                tag = forum_tag(channel, str(tag_id) if tag_id else None)
            except UserError as exc:
                raise DeliveryDelay from exc
            info = await channel.create_thread(
                name=name,
                content=intro,
                applied_tags=[tag] if tag else [],
                allowed_mentions=NO_PINGS,
            )
            thread = info.thread
        elif not thread:
            thread = await channel.create_thread(name=name, type=discord.ChannelType.public_thread)
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE event_closures SET feedback_thread=? WHERE event_id=?",
                (thread.id, event_id),
            )
            await conn.execute(
                "INSERT OR IGNORE INTO jobs(key,kind,subject_id,user_id,data) "
                "SELECT 'review-dm:' || event_id || ':' || user_id,"
                "'review_dm',event_id,user_id,'{}' "
                "FROM attendance WHERE event_id=? AND status='present'",
                (event_id,),
            )

    async def feedback_moderator(self, guild, closure, custom):
        from .access import verified_member

        picked = (custom or {}).get("approved_by") or closure.get("recorded_by") or guild.owner_id
        candidates = [picked, guild.owner_id]
        candidates.extend(
            m.id
            for m in guild.members
            if not m.bot and staff(guild, m, self.bot.config.organizer_role_id)
        )
        for uid in dict.fromkeys(candidates):
            member = await verified_member(guild, uid)
            if member and staff(guild, member, self.bot.config.organizer_role_id):
                return member
        return None

    async def post_feedback(self, guild, feedback_id, *, internal, data=None):
        data = data or {}
        version = data.get("version", 1)
        entry = await self.db.one(
            "SELECT f.*,e.title,e.archived,c.feedback_thread,c.recorded_by "
            "FROM feedback f JOIN event_closures c ON c.event_id=f.event_id "
            "JOIN events e ON e.id=f.event_id WHERE f.id=?",
            (feedback_id,),
        )
        if entry and not entry["anonymous"] and not await self.member(guild, entry["user_id"]):
            return "skipped"
        if not entry or entry["archived"] or entry["revision"] != version:
            return "skipped"
        embed = feedback_embed(entry["title"], entry, internal=internal)
        if internal:
            custom = await self.db.one(
                "SELECT * FROM feedback_config WHERE event_id=?", (entry["event_id"],)
            )
            settings = await self.settings()
            if not custom and not settings:
                raise DeliveryDelay
            private = custom["history"] if custom else settings["feedback_log"]
            if private:
                channel = guild.get_channel(private)
                if not private_log(guild, channel, self.bot.config.organizer_role_id):
                    raise DeliveryDelay
            else:
                channel = await self.feedback_moderator(guild, entry, custom)
                if not channel:
                    raise DeliveryDelay
            embed.set_footer(text=f"Версия {version}")
            if data.get("before"):
                before = data["before"]
                mode = "скрыто" if before["anonymous"] else "видно"
                summary = f"Оценки {before['ratings']} · имя {mode}"
                embed.add_field(
                    name="До правки", value=(summary + "\n" + escaped(before["comment"]))[:1024]
                )
            await channel.send(
                embed=embed,
                allowed_mentions=NO_PINGS,
            )
            async with self.db.transaction() as conn:
                key = (
                    f"review-post:{feedback_id}"
                    if version == 1
                    else f"review-post:{feedback_id}:{version}"
                )
                await enqueue(conn, key, "review_post", feedback_id, version=version)
            return "sent"
        channel = guild.get_thread(entry["feedback_thread"])
        if channel is None:
            channel = await guild.fetch_channel(entry["feedback_thread"])
        if not isinstance(channel, discord.Thread):
            raise DeliveryDelay
        if entry["message_id"]:
            msg = channel.get_partial_message(entry["message_id"])
            await msg.edit(embed=embed, allowed_mentions=NO_PINGS)
            message_id = entry["message_id"]
        else:
            message = await channel.send(embed=embed, allowed_mentions=NO_PINGS)
            message_id = message.id if isinstance(message.id, int) else None
        await self.db.write(
            "UPDATE feedback SET message_id=?,posted_version=? WHERE id=?",
            (message_id, version, feedback_id),
        )
        return "sent"

    async def reassign_roll_call(self, guild, event_id, previous):
        candidates = [
            member.id
            for member in guild.members
            if member.id != previous
            and not member.bot
            and staff(guild, member, self.bot.config.organizer_role_id)
        ]
        async with self.db.transaction() as conn:
            for uid in candidates:
                key = f"roll-call-dm:{event_id}:{uid}"
                if not await fetch_one(conn, "SELECT 1 FROM jobs WHERE key=?", (key,)):
                    await enqueue(conn, key, "roll_call_dm", event_id, uid)
                    break

    async def notify_staff(self, guild, event_id):
        info = await self.review_info(event_id)
        if not info or info["recorded_at"] is not None:
            return "skipped"
        from .domain import audience_ids

        event = await self.bot.planner.event(event_id)
        recipients = set()
        for uid in audience_ids(guild, event) if event else ():
            member = await self.member(guild, uid)
            if member and staff(guild, member, self.bot.config.organizer_role_id):
                recipients.add(member.id)
        if not recipients:
            for candidate in guild.members:
                if not candidate.bot and staff(guild, candidate, self.bot.config.organizer_role_id):
                    recipients.add(candidate.id)
                    break
        if not recipients:
            raise DeliveryDelay
        async with self.db.transaction() as conn:
            for user_id in recipients:
                await enqueue(
                    conn, f"roll-call-dm:{event_id}:{user_id}", "roll_call_dm", event_id, user_id
                )

    async def denied_fallback(self, guild, member):
        settings = await self.db.one(
            "SELECT denied_channel_id AS denied_channel FROM instance WHERE id=1"
        )
        if not settings or not settings["denied_channel"]:
            return
        channel = guild.get_channel(settings["denied_channel"])
        if (
            isinstance(channel, discord.TextChannel)
            and channel.permissions_for(member).view_channel
        ):
            await channel.send(
                f"<@{member.id}>, проверь доступ к роли участника через /профиль показать.",
                allowed_mentions=discord.AllowedMentions(
                    users=[member], everyone=False, roles=False
                ),
            )

    async def send_dm(self, member, job, data):
        from .community_ui import entry_view

        kind, subject = job["kind"], job["subject_id"]
        view, color = None, 0xA878FF
        if kind == "debug_attendance":
            from .attendance import ATTENDANCE_LABELS

            title = "🧪 Тест явки · " + ATTENDANCE_LABELS[data["mark"]]
            blurb = "Проверка без события. Статистика и репутация не изменятся."
            if data["mark"] == "present":
                blurb += (
                    "\nОткрой форму, чтобы проверить отзыв. Результат увидишь только ты. "
                    f"Форма доступна до <t:{data['expires']}:t>."
                )
                view = entry_view(subject, ("debug_feedback", "Проверить отзыв"))
        elif kind in ("review_dm", "roll_call_dm", "attendance_dm"):
            event = await self.bot.planner.event(subject)
            if not event:
                return "skipped"
            title = event["title"]
            if kind == "attendance_dm" and not await self.db.one(
                "SELECT 1 FROM attendance WHERE event_id=? AND user_id=? AND status=?",
                (subject, member.id, data["mark"]),
            ):
                return "skipped"
            if kind == "review_dm":
                if not await self.db.one(
                    "SELECT 1 FROM attendance WHERE event_id=? AND user_id=? AND status='present'",
                    (subject, member.id),
                ):
                    return "skipped"
                blurb = (
                    "Как прошло событие? Открой форму и поделись впечатлениями. "
                    "Можно скрыть имя в обсуждении."
                )
                view = entry_view(subject, ("feedback", "Оставить отзыв"))
            elif kind == "roll_call_dm":
                info = await self.review_info(subject)
                if not info or info["recorded_at"] is not None:
                    return "skipped"
                opener = "Событие завершено" if info["closed_at"] else "Ожидается сверка явки"
                blurb = f"{opener}. Подтверди явку по событию #{subject}."
                view = entry_view(subject, ("attendance", "Отметить явку"))
            else:
                marks = {
                    "present": "Явка засчитана",
                    "absent": "Отмечена неявка",
                    "excused": "Неявка признана уважительной",
                }
                state = data if data.get("name") else await self.attendance.reputation(member.id)
                blurb = f"**{marks[data['mark']]}**\n{reputation_text(state)}"
                if data["correction"]:
                    blurb = "Отметку исправили.\n" + blurb
                if data["mark"] == "absent" and data["strikes"] == 2 and not data["blocked_until"]:
                    blurb += (
                        "\nСледующая неявка в текущем окне может снизить репутацию сильнее. "
                        "Доступ и восстановление видны в /я → Репутация."
                    )
        elif kind == "event_edited":
            event = await self.bot.planner.event(subject)
            if (
                not event
                or event["side"] != "MEM"
                or event["state"] in ("done", "canceled")
                or not await self.db.one(
                    "SELECT 1 FROM interests WHERE event_id=? AND user_id=?",
                    (event["discord_id"], member.id),
                )
            ):
                return "skipped"
            title = "Изменения события · " + event["title"]
            fields = {
                "title": "Название",
                "description": "Описание",
                "starts": "Начало",
                "ends": "Окончание",
            }
            blurb = "\n".join(
                f"{fields[k]} · "
                + (
                    f"<t:{v}:F>"
                    if k in ("starts", "ends") and v is not None
                    else escaped(v)
                    if v is not None
                    else "без времени"
                )
                for k, v in data.items()
                if k in fields
            )
            if data.get("reminders"):
                offsets = await self.bot.notifier.subscription_offsets(
                    event["discord_id"], member=member
                )
                blurb = "Напоминания · " + (
                    reminder_timing(offsets) if offsets else "нет предстоящих"
                )
        elif kind == "event_cancelled":
            title, blurb = "Событие отменено", escaped(data["title"])
        elif kind == "interest_dm":
            subscription = await self.db.one(
                "SELECT 1 FROM interests i JOIN role_events e ON i.event_id=e.id "
                "WHERE i.user_id=? AND e.id=? AND e.status IN ('scheduled','active') "
                "AND (e.ends IS NULL OR e.ends>?)",
                (member.id, subject, int(time.time())),
            )
            if not subscription:
                return "skipped"
            event = await self.db.one(
                "SELECT id,title,state FROM events WHERE discord_id=? AND archived=0", (subject,)
            )
            if event and event["state"] in ("done", "canceled"):
                return "skipped"
            title = event["title"] if event else "Запись на событие"
            from .reputation import event_access

            current = await self.attendance.reputation(member.id)
            if data["blocked_until"] and not current["blocked_until"]:
                return "skipped"
            if current["blocked_until"]:
                data["blocked_until"] = current["blocked_until"]
                blurb = "Роль участника временно недоступна.\n" + reputation_text(current)
            elif (mode := await event_access(self.db, member.id, (event or {}).get("id"))) in (
                "approval",
                "closed",
            ):
                blurb = (
                    (
                        "Запись ждёт одобрения организатора."
                        if mode == "approval"
                        else "Запись закрыта по репутации. Допуск может одобрить организатор."
                    )
                    + "\n"
                    + reputation_text(current)
                )
            elif data["granted"]:
                blurb = grant_notice(
                    current, await self.bot.notifier.subscription_offsets(subject, member=member)
                )
            else:
                offsets = await self.bot.notifier.subscription_offsets(subject, member=member)
                blurb = "Твоя запись учтена.\n" + reputation_text(current)
                if offsets:
                    blurb += "\nНапоминания · " + reminder_timing(offsets)
            if not current["blocked_until"] and mode == "warn":
                blurb += "\nУчастие доступно с предупреждением о текущей репутации."
            muted = await self.bot.notifier.event_muted((event or {}).get("id"), subject, member.id)
            action = (
                ("unmute_event", "Включить напоминания")
                if muted
                else ("mute_event", "Отключить напоминания")
            )
            view = entry_view(subject, action)
            blurb += "\nКнопкой можно отключить и снова включить напоминания об этом событии."
        elif kind == "reputation_dm":
            title = "Репутация на сервере"
            if "mark" in data:
                from .attendance import ATTENDANCE_LABELS

                blurb = (
                    f"{ATTENDANCE_LABELS[data['mark']]} · {data['day']}\n{escaped(data['reason'])}"
                )
            elif "delta" in data:
                blurb = (
                    f"Организатор изменил баланс на {data['delta']:+d}."
                    f"\nПричина · {escaped(data['reason'])}"
                )
            elif "reason" in data:
                blurb = f"Организатор изменил статус.\nПричина · {escaped(data['reason'])}"
            else:
                blurb = "Срок ограничения на выдачу роли закончился."
            blurb += "\n" + reputation_text(await self.attendance.reputation(member.id))
        elif kind == "request":
            row = await self.db.one(
                "SELECT * FROM requests WHERE id=? AND state='pending' AND expires>?",
                (subject, int(time.time())),
            )
            if not row:
                return "skipped"
            title = "Запрос на публикацию твоего профиля"
            blurb = (
                f"<@{row['requester']}> просит показать твой профиль в <#{row['channel_id']}>. "
                "При согласии Julian отправит профиль в этот канал и отметит запросившего. "
                f"Ответить можно до <t:{row['expires']}:f>."
            )
            view = entry_view(
                subject,
                ("profile_preview", "Предпросмотр"),
                ("profile_yes", "Разрешить"),
                ("profile_no", "Отклонить"),
            )
        elif kind == "declined":
            title, blurb = "Запрос на профиль", f"<@{data['owner']}> отклонил запрос."
        elif kind == "achievement":
            title = "Новое достижение"
            blurb = f"{data['emoji']} **{escaped(data['name'])}**"
        elif kind == "star":
            title = "Тебе подарили звёздочку"
            blurb = f"⭐ От <@{data['actor']}>\n{escaped(data['message'])}"
        else:
            raise RuntimeError(f"Unknown DM kind: {kind}")
        options = {"view": view} if view else {}
        embed = discord.Embed(title=title[:256], description=blurb, color=color)
        if kind in ("review_dm", "roll_call_dm", "attendance_dm") and "id" in job:
            marker = f"Julian · #{subject} · {job['id']}"
            embed.set_footer(text=marker)
            if job.get("started_at"):
                since = datetime.fromtimestamp(job["started_at"] - 5, UTC)
                async for message in member.history(after=since, limit=None):
                    if message.author.id == self.bot.user.id and any(
                        e.footer.text == marker for e in message.embeds
                    ):
                        return "sent"
            await self.db.write(
                "UPDATE jobs SET started_at=coalesce(started_at,unixepoch()) WHERE id=?",
                (job["id"],),
            )
            options["nonce"] = f"jul-{job['id']}"
        if kind in (
            "review_dm",
            "roll_call_dm",
            "event_edited",
            "event_cancelled",
            "achievement",
            "request",
            "declined",
        ):
            job["failure_preview"] = f"{title}\n{blurb}"
        await member.send(
            embed=embed,
            allowed_mentions=NO_PINGS,
            **options,
        )
