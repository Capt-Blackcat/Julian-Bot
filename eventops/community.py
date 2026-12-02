import json
import logging
import time

import discord

from .attendance import reputation_text
from .community_db import enqueue
from .domain import UserError, clean_entry, fetch_one
from .profiles import Profiles
from .ui import escaped, stamp

log = logging.getLogger(__name__)
NO_PINGS = discord.AllowedMentions.none()
FEEDBACK_LABELS = ("Общая", "Техника", "Сюжет", "Маппинг", "Организация")
REVIEW_COMMENT_LIMIT = 900
JOB_BATCH = 30


class DeliveryDelay(Exception):
    """A preflight failure. No Discord operation has been attempted."""


def staff(guild, member, organizer_role_id):
    return member.id == guild.owner_id or any(role.id == organizer_role_id for role in member.roles)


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


def private_log(guild, channel, organizer_role_id):
    if not isinstance(channel, discord.TextChannel):
        return False
    if channel.permissions_for(guild.default_role).view_channel:
        return False
    for target, overwrite in channel.overwrites.items():
        if overwrite.view_channel is not True:
            continue
        if isinstance(target, discord.Role):
            if not (
                target.id == organizer_role_id
                or target.permissions.administrator
                or target.is_bot_managed()
                and target.tags.bot_id == guild.me.id
            ):
                return False
        elif isinstance(target, discord.Member):
            if target.id != guild.me.id and not (
                target.guild_permissions.administrator or staff(guild, target, organizer_role_id)
            ):
                return False
        elif target.id != organizer_role_id and target.id != guild.me.id:
            return False
    perms = channel.permissions_for(guild.me)
    return perms.view_channel and perms.send_messages and perms.embed_links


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


def feedback_embed(title, entry, *, internal):
    user_id = entry["user_id"]
    identity = f"<@{user_id}>" if internal or not entry["anonymous"] else "Аноним"
    if internal:
        mode = "анонимно в обсуждении" if entry["anonymous"] else "с именем в обсуждении"
        identity += f" · ID {user_id} · {mode}"
    ratings = json.loads(entry["ratings"])
    lines = [
        f"**{label}** · {stars}/5" for label, stars in zip(FEEDBACK_LABELS, ratings, strict=True)
    ]
    embed = discord.Embed(
        title=f"Отзыв · {title}"[:256],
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
        return await self.db.one("SELECT * FROM profiles.settings WHERE id=1")

    def restriction_role(self, guild, role_id):
        role = guild.get_role(role_id)
        if (
            not role
            or role.id
            in (guild.id, self.bot.config.event_role_id, self.bot.config.organizer_role_id)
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
        self.restriction_role(guild, role_id)
        if not isinstance(review, discord.TextChannel | discord.ForumChannel):
            raise UserError("Для отзывов выбери форум или текстовый канал.")
        if review.id == history.id or not private_log(
            guild, history, self.bot.config.organizer_role_id
        ):
            raise UserError(
                "Выбери отдельный закрытый лог, доступный админам или «Организатору» и Julian."
            )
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
        await self.db.write(
            "INSERT INTO profiles.settings(id,restriction_role,feedback_channel,feedback_log,"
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
        await self.db.write(
            "UPDATE profiles.jobs SET retry_at=0 WHERE status='queued' "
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
        configured = settings["restriction_role"] if settings else None
        role = None
        if configured:
            try:
                role = self.restriction_role(guild, configured)
            except UserError as exc:
                log.warning("Restriction role unavailable: %s", exc)
        rows = await self.db.rows(
            "SELECT user_id,blocked_until,applied_role FROM profiles.reputation "
            "WHERE blocked_until>? OR applied_role IS NOT NULL",
            (now,),
        )
        for row in rows:
            try:
                # The member intent updates this cache on joins and leaves.
                member = guild.get_member(row["user_id"])
                if not member or member.bot:
                    continue
                assigned = row["applied_role"]
                wanted = configured if row["blocked_until"] and row["blocked_until"] > now else None
                if wanted and not role:
                    continue
                held = {item.id for item in member.roles}
                previous = guild.get_role(assigned) if assigned and assigned != wanted else None
                if previous and assigned in held:
                    await member.remove_roles(previous, reason="Julian: ограничение завершилось")
                if wanted and wanted not in held:
                    # Record intent first so a crash after the API call can't orphan the role.
                    await self.db.write(
                        "UPDATE profiles.reputation SET applied_role=? WHERE user_id=?",
                        (wanted, member.id),
                    )
                    await member.add_roles(role, reason="Julian: ограничение за неявки")
                elif assigned != wanted:
                    await self.db.write(
                        "UPDATE profiles.reputation SET applied_role=? WHERE user_id=?",
                        (wanted, member.id),
                    )
            except discord.HTTPException as exc:
                log.warning("Could not update restriction role for %s: %s", row["user_id"], exc)

    async def feedback(self, event_id, user_id, anonymous, ratings, comment):
        if len(ratings) != len(FEEDBACK_LABELS) or any(rate not in range(1, 6) for rate in ratings):
            raise UserError("Все пять оценок должны быть от 1 до 5.")
        comment = clean_entry(comment, REVIEW_COMMENT_LIMIT, "Комментарий", optional=True)
        async with self.db.transaction() as conn:
            valid = await fetch_one(
                conn,
                "SELECT c.feedback_thread FROM profiles.event_closures c "
                "WHERE c.event_id=? AND EXISTS(SELECT 1 FROM profiles.attendance a "
                "WHERE a.event_id=c.event_id AND a.user_id=? AND a.status='present')",
                (event_id, user_id),
            )
            if not valid or not valid["feedback_thread"]:
                raise UserError("Форма доступна только участникам этого события.")
            cur = await conn.execute(
                "INSERT OR IGNORE INTO profiles.feedback"
                "(event_id,user_id,anonymous,ratings,comment) VALUES(?,?,?,?,?)",
                (event_id, user_id, int(anonymous), json.dumps(ratings), comment),
            )
            if not cur.rowcount:
                raise UserError("Твой отзыв об этом событии уже принят.")
            await enqueue(conn, f"review-log:{cur.lastrowid}", "review_log", cur.lastrowid, user_id)

    async def review_info(self, event_id):
        return await self.db.one(
            "SELECT c.*,(SELECT count(*) FROM profiles.feedback f "
            "WHERE f.event_id=c.event_id) AS count, "
            "(SELECT count(*) FROM profiles.feedback f JOIN profiles.jobs p "
            "ON p.key='review-post:' || f.id WHERE f.event_id=c.event_id "
            "AND p.status='sent') AS posted, "
            "(SELECT count(*) FROM profiles.jobs j WHERE j.subject_id=c.event_id "
            "AND j.kind='review_dm' AND j.status='sent') AS invited, "
            "(SELECT count(*) FROM profiles.jobs j WHERE j.subject_id=c.event_id "
            "AND j.kind='review_dm' AND j.status='closed_dm') AS closed_dm, "
            "(SELECT status FROM profiles.jobs j WHERE j.key='review-setup:' || c.event_id) "
            "AS status "
            "FROM profiles.event_closures c WHERE c.event_id=?",
            (event_id,),
        )

    async def process_tasks(self, guild):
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
            try:
                task = await self.bot.planner.task(job["task_id"])
                if task and str(job["user_id"]) in json.loads(task["assignments"]):
                    member = await self.member(guild, job["user_id"])
                    if member:
                        actor = job["actor_id"]
                        due = (
                            stamp(task["deadline"], self.bot.config.timezone)
                            if task["deadline"] is not None
                            else "Пока нет"
                        )
                        assigner = f"<@{actor}>" if actor else "Julian"
                        await member.send(
                            embed=discord.Embed(
                                title=f"Тебе назначили задачу #{task['id']} · {task['title']}",
                                description=(
                                    f"**Событие** · {escaped(task['event_title'])}\n"
                                    f"**Кто назначил** · {assigner}\n**Дедлайн** · {due}"
                                ),
                                color=0xA878FF,
                            ),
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
            await self.db.write(
                "UPDATE task_assignment_dm SET status=? WHERE id=?", (status, job["id"])
            )

    async def process(self):
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if not guild or guild.unavailable:
            return
        now = int(time.time())
        if await self.attendance.refresh_expired(now):
            self.bot.roles.requested = True
        await self.sync_restriction_roles(guild, now)
        await self.process_tasks(guild)
        jobs = await self.db.rows(
            "SELECT * FROM profiles.jobs WHERE status='queued' AND retry_at<=? ORDER BY id LIMIT ?",
            (now, JOB_BATCH),
        )
        for job in jobs:
            async with self.db.transaction() as conn:
                cur = await conn.execute(
                    "UPDATE profiles.jobs SET status='sending' WHERE id=? AND status='queued'",
                    (job["id"],),
                )
                if not cur.rowcount:
                    continue
            retry_at = 0
            try:
                status = await self.deliver(guild, job) or "sent"
            except DeliveryDelay:
                status, retry_at = "queued", now + 120
            except discord.HTTPException as exc:
                known = exc.status in (400, 403, 404) and job["kind"] in (
                    "review_setup",
                    "review_log",
                    "review_post",
                )
                status, retry_at = ("queued", now + 300) if known else ("uncertain", 0)
                log.warning("Delivery %s (%s): %s", job["id"], job["kind"], exc)
            except Exception:
                status = "uncertain"
                log.exception("Delivery %s failed (%s)", job["id"], job["kind"])
            await self.db.write(
                "UPDATE profiles.jobs SET status=?,retry_at=? WHERE id=?",
                (status, retry_at, job["id"]),
            )

    async def deliver(self, guild, job):
        kind, subject = job["kind"], job["subject_id"]
        data = json.loads(job["data"])
        if kind == "review_setup":
            return await self.open_discussion(guild, subject)
        if kind in ("review_log", "review_post"):
            return await self.post_feedback(guild, subject, internal=kind == "review_log")
        if kind == "roll_call":
            return await self.notify_staff(guild, subject)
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
        member = await self.member(guild, job["user_id"])
        if not member:
            return "skipped"
        try:
            return await self.send_dm(member, job, data)
        except discord.Forbidden:
            if kind == "interest_dm" and data.get("blocked_until"):
                await self.denied_fallback(guild, member)
            if kind == "roll_call_dm" and member.id != guild.owner_id:
                async with self.db.transaction() as conn:
                    await enqueue(
                        conn,
                        f"roll-call-dm:{subject}:{guild.owner_id}",
                        kind,
                        subject,
                        guild.owner_id,
                    )
            return "closed_dm"

    async def open_discussion(self, guild, event_id):
        closure = await self.review_info(event_id)
        if not closure or not closure["closed_at"] or closure["feedback_thread"]:
            return "skipped"
        event = await self.bot.planner.event(event_id)
        if not event or event["state"] != "done":
            return "skipped"
        settings = await self.settings()
        if not settings:
            raise DeliveryDelay
        channel = guild.get_channel(settings["feedback_channel"])
        history = guild.get_channel(settings["feedback_log"])
        if not private_log(guild, history, self.bot.config.organizer_role_id):
            raise DeliveryDelay
        name = event["title"][:100]
        intro = "Отзывы об ивенте. Julian добавит ответы из личной формы."
        if isinstance(channel, discord.ForumChannel):
            try:
                tag = forum_tag(
                    channel, str(settings["forum_tag"]) if settings["forum_tag"] else None
                )
            except UserError as exc:
                raise DeliveryDelay from exc
            info = await channel.create_thread(
                name=name,
                content=intro,
                applied_tags=[tag] if tag else [],
                allowed_mentions=NO_PINGS,
            )
            thread = info.thread
        elif isinstance(channel, discord.TextChannel):
            thread = await channel.create_thread(name=name, type=discord.ChannelType.public_thread)
        else:
            raise DeliveryDelay
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE profiles.event_closures SET feedback_thread=? WHERE event_id=?",
                (thread.id, event_id),
            )
            await conn.execute(
                "INSERT OR IGNORE INTO profiles.jobs(key,kind,subject_id,user_id,data) "
                "SELECT 'review-dm:' || event_id || ':' || user_id,"
                "'review_dm',event_id,user_id,'{}' "
                "FROM profiles.attendance WHERE event_id=? AND status='present'",
                (event_id,),
            )

    async def post_feedback(self, guild, feedback_id, *, internal):
        entry = await self.db.one(
            "SELECT f.*,e.title,c.feedback_thread FROM profiles.feedback f "
            "JOIN profiles.event_closures c ON c.event_id=f.event_id "
            "JOIN events e ON e.id=f.event_id WHERE f.id=?",
            (feedback_id,),
        )
        if not entry:
            return "skipped"
        if internal:
            settings = await self.settings()
            channel = guild.get_channel(settings["feedback_log"]) if settings else None
            if not private_log(guild, channel, self.bot.config.organizer_role_id):
                raise DeliveryDelay
        else:
            channel = guild.get_thread(entry["feedback_thread"])
            if channel is None:
                channel = await guild.fetch_channel(entry["feedback_thread"])
            if not isinstance(channel, discord.Thread):
                raise DeliveryDelay
        await channel.send(
            embed=feedback_embed(entry["title"], entry, internal=internal),
            allowed_mentions=NO_PINGS,
        )
        if internal:
            async with self.db.transaction() as conn:
                await enqueue(conn, f"review-post:{feedback_id}", "review_post", feedback_id)

    async def notify_staff(self, guild, event_id):
        info = await self.review_info(event_id)
        if not info or info["recorded_at"] is not None:
            return "skipped"
        leads = await self.db.rows(
            "SELECT user_id FROM event_assignees WHERE event_id=?", (event_id,)
        )
        recipients = set()
        for lead in leads:
            member = await self.member(guild, lead["user_id"])
            if member and staff(guild, member, self.bot.config.organizer_role_id):
                recipients.add(member.id)
        async with self.db.transaction() as conn:
            for user_id in recipients or {guild.owner_id}:
                await enqueue(
                    conn, f"roll-call-dm:{event_id}:{user_id}", "roll_call_dm", event_id, user_id
                )

    async def denied_fallback(self, guild, member):
        settings = await self.settings()
        if not settings or not settings["denied_channel"]:
            return
        channel = guild.get_channel(settings["denied_channel"])
        if (
            isinstance(channel, discord.TextChannel)
            and channel.permissions_for(member).view_channel
        ):
            await channel.send(
                f"<@{member.id}>, проверь доступ к роли «Ивентовый» через /профиль показать.",
                allowed_mentions=discord.AllowedMentions(
                    users=[member], everyone=False, roles=False
                ),
            )

    async def send_dm(self, member, job, data):
        from .community_ui import entry_view

        kind, subject = job["kind"], job["subject_id"]
        view, color = None, 0xA878FF
        if kind in ("review_dm", "roll_call_dm", "attendance_dm"):
            event = await self.bot.planner.event(subject)
            if not event:
                return "skipped"
            title = event["title"]
            if kind == "review_dm":
                if not await self.db.one(
                    "SELECT 1 FROM profiles.attendance WHERE event_id=? AND user_id=? "
                    "AND status='present'",
                    (subject, member.id),
                ):
                    return "skipped"
                blurb = (
                    "Как прошёл ивент? Оставь пять оценок и комментарий по желанию. "
                    "Можно скрыть имя в обсуждении. В закрытом логе организаторов имя сохраняется."
                )
                view = entry_view(subject, ("feedback", "Оставить отзыв"))
            elif kind == "roll_call_dm":
                info = await self.review_info(subject)
                if not info or info["recorded_at"] is not None:
                    return "skipped"
                opener = "Событие завершено" if info["closed_at"] else "Ивент ждёт сверки"
                blurb = f"{opener}. Подтверди явку по событию #{subject}."
                view = entry_view(subject, ("attendance", "Отметить явку"))
            else:
                marks = {
                    "present": "Явка засчитана",
                    "absent": "Отмечена неявка",
                    "excused": "Неявка признана уважительной",
                }
                blurb = f"**{marks[data['mark']]}**\n{reputation_text(data)}"
                if data["correction"]:
                    blurb = "Отметку исправили.\n" + blurb
                if data["mark"] == "absent" and data["strikes"] == 2 and not data["blocked_until"]:
                    blurb += (
                        "\nЭто вторая непогашенная неявка за 30 дней. Третья в этом окне "
                        "ограничит выдачу роли на 14 дней. Каждая явка погашает одну неявку."
                    )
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
                "SELECT title FROM events WHERE discord_id=? AND archived=0", (subject,)
            )
            title = event["title"] if event else "Запись на событие"
            current = await self.attendance.reputation(member.id)
            if data["blocked_until"] and not current["blocked_until"]:
                return "skipped"
            if current["blocked_until"]:
                data["blocked_until"] = current["blocked_until"]
                blurb = "Julian удерживает роль «Ивентовый».\n" + reputation_text(current)
            else:
                blurb = "Роль «Ивентовый» выдана." if data["granted"] else "Твоя запись учтена."
                blurb += "\n" + reputation_text(current)
        elif kind == "reputation_dm":
            title = "Репутация на сервере"
            if "reason" in data:
                blurb = f"Организатор изменил статус.\nПричина · {escaped(data['reason'])}"
            else:
                blurb = "Срок ограничения на выдачу роли закончился."
            blurb += "\n" + reputation_text(await self.attendance.reputation(member.id))
        elif kind == "request":
            row = await self.db.one(
                "SELECT * FROM profiles.requests WHERE id=? AND state='pending' AND expires>?",
                (subject, int(time.time())),
            )
            if not row:
                return "skipped"
            title = "Запрос на публикацию твоей анкеты"
            blurb = (
                f"<@{row['requester']}> просит показать твою анкету в <#{row['channel_id']}>. "
                "При согласии Julian отправит анкету в этот канал и отметит запросившего. "
                f"Ответить можно до <t:{row['expires']}:f>."
            )
            view = entry_view(
                subject,
                ("profile_preview", "Предпросмотр"),
                ("profile_yes", "Разрешить"),
                ("profile_no", "Отклонить"),
            )
        elif kind == "declined":
            title, blurb = "Запрос на анкету", f"<@{data['owner']}> отклонил запрос."
        elif kind == "achievement":
            title = "Новое достижение"
            blurb = f"{data['emoji']} **{escaped(data['name'])}** · выдал <@{data['actor']}>."
        elif kind == "star":
            title = "Тебе подарили звёздочку"
            blurb = f"⭐ От <@{data['actor']}>\n{escaped(data['message'])}"
        else:
            raise RuntimeError(f"Unknown DM kind: {kind}")
        options = {"view": view} if view else {}
        await member.send(
            embed=discord.Embed(title=title[:256], description=blurb, color=color),
            allowed_mentions=NO_PINGS,
            **options,
        )
