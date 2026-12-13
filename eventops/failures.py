"""Private curator alerts, owned by the original queue receipt."""

import json
import logging
import time

import discord

from .access import staff_channel
from .queue_ui import STATUSES

log = logging.getLogger(__name__)
FAILURES = {"failed", "denied", "closed_dm", "blocked", "uncertain"}
KINDS = {
    "review_setup": "Создание обсуждения отзывов",
    "review_dm": "Приглашение оставить отзыв",
    "review_log": "Закрытый журнал отзывов",
    "review_post": "Публикация отзыва",
    "interest_dm": "Подписка на событие",
    "attendance_dm": "Итог явки",
    "roll_call_dm": "Запрос подтверждения явки",
    "roll_call": "Ведомость явки",
    "share": "Публикация профиля",
    "share_own": "Публикация профиля",
    "star": "Звезда",
    "achievement": "Ачивка",
    "request": "Запрос профиля",
    "declined": "Отказ в публикации профиля",
    "event_edited": "Изменение события",
    "event_cancelled": "Отмена события",
    "discord_edit_panel": "Изменения в Discord",
    "discord_edit_post": "Обновление анонса",
    "debug_attendance": "Тест явки",
    "post": "Сообщение",
    "project": "Проект",
    "task": "Задача",
    "meeting": "Мит",
    "adm_notice": "Напоминание ADM",
    "group": "Группа событий",
    "event": "Событие",
}


def preview(content, options):
    parts = [content] if content else []
    for embed in [options.get("embed"), *options.get("embeds", [])]:
        if embed:
            parts.extend([embed.title, embed.description])
            parts.extend(f"{field.name} · {field.value}" for field in embed.fields)
    for file in [options.get("file"), *options.get("files", [])]:
        if file:
            parts.append(f"Вложение · {file.filename}")
    return "\n".join(str(p) for p in parts if p)


async def annotate(conn, source, key, body, target=None):
    await conn.execute(
        """UPDATE failure_alerts SET body=?,target=?
        WHERE source=? AND entry_key=?""",
        ((body or "")[:4000], target, source, json.dumps(key, separators=(",", ":"))),
    )


def destination(kind, uid):
    if not uid:
        return "Адресат не определён"
    return f"ЛС <@{uid}>" if kind == "dm" else f"Канал <#{uid}>"


async def describe(db, item):
    source = item["source"]
    key = json.loads(item["entry_key"])
    uid = key[0]
    target = item["target"]
    body = item["body"]
    if source == "deliveries":
        row = await db.one("SELECT kind,target,data FROM deliveries WHERE id=?", (uid,))
        data = json.loads(row["data"])
        title = KINDS.get(data.get("source"), "Рассылка")
        target = destination(row["kind"], row["target"])
        if not body:
            body = data.get("text") or f"{title} · {data.get('id', 'нет текста')}"
            if data.get("role"):
                body = f"<@&{data['role']}> · {body}"
            if data.get("filename"):
                body += "\nВложение · " + data["filename"]
    elif source == "task_assignment_dm":
        row = await db.one(
            """SELECT d.user_id,t.title,t.description FROM task_assignment_dm d
             LEFT JOIN tasks t ON t.id=d.task_id WHERE d.id=?""",
            (uid,),
        )
        title = "Назначение задачи"
        target = destination("dm", row["user_id"])
        body = body or f"{row['title']}\n{row['description'] or ''}"
    elif source == "journal_outbox":
        row = await db.one("SELECT * FROM journal_outbox WHERE id=?", (uid,))
        title = "Журнал действий"
        target = destination("channel", row["channel_id"])
        body = body or f"{row['operation']} · {row['object_type']} #{row['object_id']}"
    elif source == "event_announcements":
        row = await db.one(
            """SELECT a.channel_id,e.title,e.starts FROM event_announcements a
             JOIN events e ON e.id=a.event_id WHERE a.native_id=?""",
            (uid,),
        )
        title = "Анонс события"
        target = destination("channel", row["channel_id"])
        body = body or f"{row['title']} · <t:{row['starts']}:F>"
    elif source == "reminder_deliveries":
        from .notifications import REMINDER_TYPES

        kind, *route = uid.split(":")
        title = REMINDER_TYPES.get(kind, "Напоминание")
        if not target and len(route) == 2:
            target = destination(*route)
        body = body or f"{title} · <t:{key[2]}:F> · за {key[3]} мин."
    else:
        row = await db.one("SELECT * FROM jobs WHERE id=?", (uid,))
        kind = row["kind"]
        data = json.loads(row["data"])
        title = KINDS.get(kind, "Служебное уведомление")
        if kind == "share_own":
            share = await db.one(
                "SELECT kind,target FROM profile_shares WHERE id=?", (row["subject_id"],)
            )
            if share:
                target = destination(share["kind"], share["target"])
        if not target:
            target = (
                destination("channel", data["channel"])
                if data.get("channel")
                else destination("dm", row["user_id"])
                if row["user_id"]
                else "Организаторы"
            )
        # Never copy moderation evidence, private profiles or anonymous reviews.
        if kind.startswith(("moderation_", "reputation_")):
            title = "Модерация и репутация"
            body = "Конфиденциальное уведомление · содержимое скрыто"
        elif kind in ("review_log", "review_post", "share", "share_own"):
            body = "Приватные данные скрыты"
        body = body or f"{title} · запись #{row['subject_id']}"
    return title, target or "Адресат не определён", str(body)


async def flush_failures(bot):
    guild = bot.get_guild(bot.config.guild_id)
    if not guild or guild.unavailable:
        return
    now = int(time.time())
    rows = await bot.db.rows(
        """SELECT a.id FROM failure_alerts a JOIN queue_history h
        USING(source,entry_key) WHERE a.retry_at<=? AND h.changed_at>=?-86400
        ORDER BY a.id LIMIT 10""",
        (now, now),
    )
    for row in rows:
        async with bot.db.transaction() as conn:
            claimed = await conn.execute_fetchall(
                """UPDATE failure_alerts SET retry_at=?
                WHERE id=? AND retry_at<=? AND channel_id=
                    (SELECT failure_channel FROM instance WHERE id=1)
                RETURNING *""",
                (now + 300, row["id"], now),
            )
        if not claimed:
            continue
        item = claimed[0]
        try:
            title, target, body = await describe(bot.db, item)
            cfg = await bot.db.one(
                """SELECT setup_role_id,curator_user_id FROM instance
                 WHERE id=1 AND failure_channel=? AND EXISTS(
                 SELECT 1 FROM failure_alerts WHERE id=?)""",
                (item["channel_id"], item["id"]),
            )
            if not cfg:
                continue
            ch = guild.get_channel(item["channel_id"])
            if not staff_channel(guild, ch) or not ch.permissions_for(guild.me).send_messages:
                continue
            rid = cfg["setup_role_id"]
            role = guild.get_role(rid) if rid and rid != guild.id else None
            user = cfg["curator_user_id"] or (None if role else guild.owner_id)
            tags = ([f"<@&{rid}>"] if role else []) + ([f"<@{user}>"] if user else [])
            allowed = discord.AllowedMentions(
                everyone=False,
                replied_user=False,
                roles=[role] if role else False,
                users=[discord.Object(id=user)] if user else False,
            )
            state = STATUSES[item["status"]]
            header = (
                "Доставка не подтверждена" if item["status"] == "uncertain" else "Не доставлено"
            )
            prefix = f"{' '.join(tags)} · ⚠️ **{header}**\n{title} → {target} · {state}"
            body = discord.utils.escape_mentions(body)
            options = {"allowed_mentions": allowed, "nonce": f"fail-{item['id']}"}
            if ch.permissions_for(guild.me).embed_links:
                options["embed"] = discord.Embed(
                    title="Состав отправки", description=body[:4000], color=0xE67E22
                )
            else:
                prefix += "\n" + body[:1650]
            await ch.send(prefix, **options)
        except (discord.HTTPException, TimeoutError, OSError):
            log.warning("Curator alert %s deferred", item["id"])
        except Exception:
            log.exception("Could not prepare curator alert %s", item["id"])
        else:
            await bot.db.write("DELETE FROM failure_alerts WHERE id=?", (item["id"],))
