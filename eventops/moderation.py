"""Private moderation records and their effects on the existing reputation ledger."""

import json
import time

import discord

from .access import staff_channel, verified_member
from .attendance import recompute, replay
from .bot_feedback import dm_text
from .community_db import enqueue
from .domain import UserError, fetch_one

KINDS = {
    "watch": "Наблюдение",
    "violation": "Нарушение",
    "warning": "Предупреждение",
    "points": "Снятие баллов",
    "ban": "Ограничение участия",
}
ACTIONS = {
    "create": "Регистрация",
    "convert": "Подтверждение нарушения",
    "note": "Заметка",
    "edit": "Редактирование",
    "extend": "Продление",
    "expire": "Срок истёк",
    "close": "Закрытие",
    "void": "Аннулирование",
}


async def can_manage(bot, interaction):
    if (
        interaction.guild_id != bot.config.guild_id
        or not interaction.guild
        or not isinstance(interaction.user, discord.Member)
        or interaction.user.bot
    ):
        return False
    return await member_can_manage(bot, interaction.guild, interaction.user)


async def member_can_manage(bot, guild, member):
    from .access import staff

    if not member or member.bot:
        return False
    row = await bot.db.one("SELECT moderation_roles FROM instance WHERE id=1")
    roles = set(json.loads(row["moderation_roles"]))
    if not roles:
        return staff(guild, member, bot.config.organizer_role_id)
    return any(r.id in roles and r.id != guild.id for r in member.roles)


def active(case, now):
    return case["closed"] is None and (case["until"] is None or case["until"] > now)


def summary(case):
    text = KINDS[case["kind"]] + " · " + discord.utils.escape_markdown(case["reason"])
    if case["parent"] and case["kind"] in ("points", "ban", "warning"):
        text += f" · нарушение #{case['parent']}"
    if case["kind"] == "points":
        text += f" · −{case['amount']}"
    if case["until"]:
        text += f" · до <t:{case['until']}:f>"
    if case["closed"]:
        text += " · закрыто"
    return text


async def change(
    db,
    user,
    actor,
    token,
    action,
    reason,
    *,
    kind=None,
    case_id=None,
    expected=None,
    days=None,
    amount=None,
    public=False,
    note="",
    category="",
    reputation_rule=None,
    reputation_delta=None,
    expected_reputation=None,
    notify=None,
    now=None,
):
    now = int(time.time()) if now is None else now
    reason, note = reason.strip(), note.strip()
    category = " ".join(category.split())
    if len(category) > 60:
        raise UserError("Укажи тип нарушения до 60 символов.")
    if not reason or len(reason) > 400 or len(note) > 1200:
        raise UserError("Укажи причину до 400 символов и заметку до 1200.")
    if days is not None and not 1 <= days <= 3650:
        raise UserError("Срок — от 1 до 3650 дней.")
    until = now + days * 86400 if days else None
    async with db.transaction() as conn:
        old = await fetch_one(
            conn, "SELECT case_id FROM moderation_history WHERE token=?", (token,)
        )
        if old:
            return old["case_id"]
        if expected_reputation is not None and await replay(conn, user, now) != expected_reputation:
            raise UserError("Репутация изменилась. Открой новый предпросмотр.")
        case = (
            await fetch_one(
                conn, "SELECT * FROM moderation_cases WHERE id=? AND user_id=?", (case_id, user)
            )
            if case_id
            else None
        )
        if case_id and (not case or case["revision"] != expected or not active(case, now)):
            raise UserError("Запись изменилась или закрыта. Открой карточку заново.")
        entry_id = None
        if action in ("create", "convert"):
            if kind not in KINDS:
                raise UserError("Выбери тип записи.")
            if action == "convert":
                if not case or case["kind"] != "watch" or kind != "violation":
                    raise UserError("Выбери действующее наблюдение.")
                await conn.execute(
                    "UPDATE moderation_cases SET closed=?,revision=? WHERE id=?",
                    (now, token, case_id),
                )
            elif kind in ("warning", "points", "ban"):
                if not case or case["kind"] != "violation":
                    raise UserError("Сначала выбери подтверждённое нарушение.")
                public = case["public"]
            elif case:
                raise UserError("Открой новую запись.")
            if kind == "watch":
                public = False
            if kind == "ban" and not until:
                raise UserError("Укажи срок ограничения.")
            if kind == "points" and not (amount and 1 <= amount <= 10000):
                raise UserError("Укажи от 1 до 10000 баллов.")
            cur = await conn.execute(
                """INSERT INTO moderation_cases
                (user_id,actor_id,kind,parent,reason,public,amount,until,created,revision,category,category_key)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    user,
                    actor,
                    kind,
                    case_id,
                    reason,
                    int(public),
                    amount if kind == "points" else 0,
                    until if kind != "violation" else None,
                    now,
                    token,
                    category if kind == "violation" else "",
                    category.casefold() if kind == "violation" else "",
                ),
            )
            case_id = cur.lastrowid
            if kind == "violation":
                from .reputation import ledger_entry, rules

                choices = await rules(conn, "violation")
                chosen = next((r for r in choices if r["key"] == reputation_rule), None)
                if reputation_rule is not None and reputation_rule != "none" and chosen is None:
                    raise UserError("Правило нарушения изменилось. Открой форму заново.")
                if reputation_rule is None:
                    chosen = next(iter(choices), None)
                if (
                    chosen is not None
                    and reputation_delta is not None
                    and chosen["delta"] != reputation_delta
                ):
                    raise UserError("Баллы правила изменились. Открой новый предпросмотр.")
                entry_id = await ledger_entry(
                    conn,
                    user,
                    actor,
                    chosen,
                    reason,
                    now,
                    source=f"case:{case_id}",
                    notify=notify is None,
                    log_to_moderation=False,
                )
            elif kind == "points":
                from .reputation import ledger_entry

                entry_id = await ledger_entry(
                    conn,
                    user,
                    actor,
                    {"key": "case_points", "name": "Снятие баллов", "delta": -amount},
                    reason,
                    now,
                    source=f"case-points:{case_id}",
                    notify=notify is None,
                    log_to_moderation=False,
                )
        else:
            if not case:
                raise UserError("Выбери запись.")
            kind = case["kind"]
            if action == "extend" and days and kind != "violation":
                await conn.execute(
                    "UPDATE moderation_cases SET until=?,revision=? WHERE id=?",
                    (max(now, case["until"] or now) + days * 86400, token, case_id),
                )
            elif action in ("close", "void"):
                await conn.execute(
                    "UPDATE reputation_actions SET voided_at=?,voided_by=?,void_reason=? "
                    "WHERE user_id=? AND source_key IN (?,?) AND voided_at IS NULL",
                    (now, actor, reason, user, f"case:{case_id}", f"case-points:{case_id}"),
                )
                await conn.execute(
                    "UPDATE moderation_cases SET closed=?,revision=? "
                    "WHERE (id=? OR parent=?) AND closed IS NULL",
                    (now, token, case_id, case_id),
                )
            elif action == "edit" and kind in ("watch", "violation"):
                await conn.execute(
                    "UPDATE moderation_cases SET "
                    "reason=?,category=?,category_key=?,revision=? WHERE id=?",
                    (reason, category, category.casefold(), token, case_id),
                )
            elif action == "note":
                await conn.execute(
                    "UPDATE moderation_cases SET revision=? WHERE id=?", (token, case_id)
                )
            else:
                raise UserError("Для продления нужен срок.")
        await conn.execute(
            """INSERT INTO moderation_history
            (case_id,actor_id,action,detail,created,token) VALUES(?,?,?,?,?,?)""",
            (case_id, actor, action, reason + ("\n" + note if note else ""), now, token),
        )
        if kind in ("points", "ban", "violation"):
            await recompute(conn, user, now, notify_status=notify is None)
        if notify and kind != "watch" and action != "note":
            await enqueue(
                conn,
                f"moderation-dm:{case_id}:{token}",
                "moderation_dm",
                case_id,
                user,
                revision=token,
                actor=actor,
                change=action,
                reason=reason,
            )
        if kind != "watch":
            await conn.execute(
                "INSERT INTO journal_outbox(channel_id,actor_id,operation,object_type,object_id) "
                "SELECT journal_channel,?,?,'moderation',? FROM instance "
                "WHERE journal_channel IS NOT NULL",
                (actor, "moderation." + action, case_id),
            )
        cfg = await fetch_one(conn, "SELECT moderation_channel FROM instance WHERE id=1", ())
        if cfg["moderation_channel"] and kind != "watch":
            await enqueue(
                conn,
                f"mod-log:{token}",
                "moderation_log",
                case_id,
                action=action,
                channel=cfg["moderation_channel"],
                entry_id=entry_id,
            )
        return case_id


async def public_history(db, user):
    rows = await db.rows(
        "SELECT c.* FROM moderation_cases c WHERE user_id=? AND public=1 "
        "AND kind!='watch' AND NOT EXISTS (SELECT 1 FROM moderation_history h "
        "WHERE h.case_id=coalesce(c.parent,c.id) AND h.action='void') "
        "AND NOT EXISTS (SELECT 1 FROM moderation_history h WHERE h.case_id=c.id "
        "AND h.action='void') "
        "ORDER BY coalesce(parent,id) DESC,id",
        (user,),
    )
    return "\n".join(f"#{r['id']} · {summary(r)}" for r in rows)


async def expire(db, now):
    async with db.transaction() as conn:
        rows = await conn.execute_fetchall(
            "SELECT id FROM moderation_cases WHERE closed IS NULL AND until<=? LIMIT 100", (now,)
        )
        for row in rows:
            key = row["id"]
            await conn.execute(
                "UPDATE moderation_cases SET closed=until,revision=? WHERE id=?", (-key, key)
            )
            await conn.execute(
                "INSERT INTO moderation_history(case_id,action,detail,created,token) "
                "VALUES(?,'expire','Истёк срок',?,?)",
                (key, now, -key),
            )


async def queue_notice(db, user, case_id, revision, actor):
    async with db.transaction() as conn:
        case = await fetch_one(
            conn, "SELECT * FROM moderation_cases WHERE id=? AND user_id=?", (case_id, user)
        )
        if not case or case["kind"] == "watch" or case["revision"] != revision:
            raise UserError("Запись изменилась. Открой её заново.")
        await enqueue(
            conn,
            f"moderation-dm:{case_id}:{revision}",
            "moderation_dm",
            case_id,
            user,
            revision=revision,
            actor=actor,
        )


async def deliver(bot, guild, job, data):
    if job["kind"] == "moderation_legacy":
        if not await member_can_manage(bot, guild, await verified_member(guild, data["actor"])):
            return "skipped"
        row = await bot.db.one(
            "SELECT * FROM reputation_actions WHERE id=? AND user_id=? "
            "AND action IN ('reset','balance','present','absent','excused')",
            (job["subject_id"], job["user_id"]),
        )
        member = await verified_member(guild, job["user_id"])
        if not row or not member:
            return "skipped"
        title = (
            f"Изменение баланса · {row['delta']:+d}"
            if row["action"] == "balance"
            else "Изменение ограничения"
            if row["action"] == "reset"
            else "Уточнение явки"
        )
        if row["action"] in ("present", "absent", "excused"):
            from .attendance import ATTENDANCE_LABELS

            title += f" · {ATTENDANCE_LABELS[row['action']]}"
        await member.send(
            dm_text(f"{title}\nПричина · {row['reason']}"),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return "sent"
    case = await bot.db.one("SELECT * FROM moderation_cases WHERE id=?", (job["subject_id"],))
    if not case:
        return "skipped"
    if job["kind"] == "moderation_log":
        cfg = await bot.db.one("SELECT moderation_channel FROM instance WHERE id=1")
        ch = guild.get_channel(cfg["moderation_channel"]) if cfg["moderation_channel"] else None
        if not staff_channel(guild, ch) or ch.id != data["channel"]:
            return "skipped"
        content = (
            f"{ACTIONS[data['action']]} · {KINDS[case['kind']]} #{case['id']}"
            f" · <@{case['user_id']}>"
        )
        if data.get("entry_id") and data["action"] in ("create", "convert"):
            entry = await bot.db.one(
                "SELECT * FROM reputation_actions WHERE id=? AND user_id=? "
                "AND source_key IN (?,?)",
                (data["entry_id"], case["user_id"],
                 f"case:{case['id']}", f"case-points:{case['id']}"),
            )
            if entry:
                author = f"<@{entry['actor_id']}>" if entry["actor_id"] else "Система"
                content = (
                    f"<@{case['user_id']}> · {KINDS[case['kind']]} #{case['id']}"
                    f" · {entry['delta']:+d} · {discord.utils.escape_markdown(entry['rule_name'])}\n"
                    f"Автор · {author} · <t:{entry['created']}:f>\n"
                    f"{discord.utils.escape_markdown(entry['reason'])}"
                )
        await ch.send(content, allowed_mentions=discord.AllowedMentions.none())
    else:
        if case["kind"] == "watch" or case["revision"] != data["revision"]:
            return "skipped"
        if not await member_can_manage(bot, guild, await verified_member(guild, data["actor"])):
            return "skipped"
        member = await verified_member(guild, case["user_id"])
        if not member:
            return "skipped"
        text = summary(case)
        if data.get("change"):
            from .attendance import reputation_text

            action = (
                "Нарушение снято"
                if data["change"] == "void"
                else f"{KINDS[case['kind']]} · {ACTIONS[data['change']]}"
            )
            reason = discord.utils.escape_markdown(data["reason"])
            state = await bot.roles.attendance.reputation(member.id)
            text = f"{action}\nПричина · {reason}\n{reputation_text(state)}"
        try:
            await member.send(dm_text(text), allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            return "closed_dm"
    return "sent"
