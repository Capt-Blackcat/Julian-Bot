import json
import re
import time
from datetime import datetime
from unicodedata import category

import discord
import emoji as emoji_data

from .attendance import DAY
from .community_db import enqueue
from .domain import (
    UserError,
    allocate_id,
    clean_entry,
    fetch_one,
    group_key,
    record_change,
    require_event,
)

CONTRIBUTIONS = {
    "player": "Участник",
    "organizer": "Организатор",
    "mapper": "Маппер",
    "actor": "Актёр",
    "other": "Другой вклад",
}
NAME_LIMIT = 50
STORY_LIMIT = 350
CHARACTER_STATUSES = {"alive": "Жив", "missing": "Без вести", "dead": "Мёртв"}
DEAD_WARNING = "Погибшего персонажа нельзя воскресить или использовать снова."
ACHIEVEMENT_LIMIT = 60
KUDOS_LIMIT = 120
CUSTOM_EMOJI = re.compile(r"<a?:[a-zA-Z0-9_]{2,32}:(\d{15,22})>")
EMOJI_CDN = re.compile(
    r"https://(?:cdn\.discordapp\.com|media\.discordapp\.net)/emojis/"
    r"(\d{15,22})\.(?:png|webp|gif|jpg|jpeg|avif)(?:\?[^\s]*)?"
)
EMOJI_NAME = re.compile(r":([a-zA-Z0-9_+\-]+):")
UNICODE_LINK = re.compile(r"\[([^\[\]]+)\]\(https://discord\.com/assets/[^()\s]+\)")


def unicode_emoji(value):
    # Keep the previously accepted symbols and add proper Unicode emoji sequences.
    return 0 < len(value) <= 64 and (
        emoji_data.purely_emoji(value)
        or (
            any(category(ch) == "So" or ch == "\u20e3" for ch in value)
            and all(
                category(ch) in {"So", "Sk", "Mn", "Me"}
                or ch == "\u200d"
                or ("\U000e0020" <= ch <= "\U000e007f")
                or (value.endswith("\u20e3") and ch in "0123456789#*")
                for ch in value
            )
        )
    )


async def checked_emoji(emoji, guild, bot):
    value = emoji.strip()
    if value.startswith("\\<"):
        value = value[1:]
    value = value.strip(chr(96))
    pasted = re.fullmatch(
        r"\[[^\]]*\]\((https://(?:cdn\.discordapp\.com|media\.discordapp\.net)/emojis/[^)\s]+)\)",
        value,
    )
    if pasted:
        value = pasted[1]
    if value.startswith("<https://") and value.endswith(">"):
        value = value[1:-1]
    link = UNICODE_LINK.fullmatch(value)
    if link:
        value = link[1]
    if unicode_emoji(value):
        return value

    custom = CUSTOM_EMOJI.fullmatch(value) or EMOJI_CDN.fullmatch(value)
    shortcode = EMOJI_NAME.fullmatch(value)
    emoji_id = (
        int(custom[1]) if custom else int(value) if re.fullmatch(r"[0-9]{15,22}", value) else None
    )
    name = shortcode[1].casefold() if shortcode else None
    if not name and not emoji_id and re.fullmatch(r"[a-zA-Z0-9_]{2,32}", value):
        name = value.casefold()

    if emoji_id is not None or name:

        def matches(item):
            return item.id == emoji_id if emoji_id is not None else item.name.casefold() == name

        local = next((item for item in guild.emojis if matches(item)), None)
        if local is None and shortcode:
            converted = emoji_data.emojize(f":{name}:", language="alias")
            if unicode_emoji(converted):
                return converted
        if local is None and hasattr(guild, "fetch_emojis"):
            try:
                local = next((item for item in await guild.fetch_emojis() if matches(item)), None)
            except discord.HTTPException:
                pass
        if local is not None:
            if local.available:
                return str(local)
            raise UserError("Этот эмодзи сервера сейчас недоступен.")
        # Only query the bot's own application, never other guilds or arbitrary URLs.
        try:
            if emoji_id is not None:
                application = await bot.fetch_application_emoji(emoji_id)
            else:
                application = next(
                    (item for item in await bot.fetch_application_emojis() if matches(item)),
                    None,
                )
        except discord.NotFound:
            application = None
        except discord.HTTPException:
            raise UserError("Не удалось проверить эмодзи приложения. Попробуй ещё раз.") from None
        if application is not None:
            return str(application)
        raise UserError(
            "Эмодзи не найден на этом сервере или в Julian. Чужие серверные эмодзи запрещены."
        )

    raise UserError("Вставь эмодзи, например 🔥, :fire: или <:name:123456789012345678>.")


async def contribution_type_for(conn, kind):
    linked = await fetch_one(conn, "SELECT id FROM contribution_types WHERE legacy_key=?", (kind,))
    if linked:
        return linked["id"]
    name = CONTRIBUTIONS.get(kind, kind)
    row = await fetch_one(
        conn,
        "SELECT id FROM contribution_types WHERE name_key=? AND legacy_key IS NULL AND archived=0",
        (group_key(name),),
    )
    if row:
        await conn.execute(
            "UPDATE contribution_types SET legacy_key=? WHERE id=?", (kind, row["id"])
        )
        return row["id"]
    while await fetch_one(
        conn, "SELECT 1 FROM contribution_types WHERE name_key=? AND archived=0", (group_key(name),)
    ):
        name += " · вклад"
    cur = await conn.execute(
        "INSERT INTO contribution_types(name,name_key,legacy_key) VALUES(?,?,?)",
        (name, group_key(name), kind),
    )
    return cur.lastrowid


async def migrate_contributions(conn):
    # Keep original attribution even where the same grant already existed under both names.
    await conn.execute("""CREATE TABLE contribution_origins AS SELECT event_id,user_id,kind,actor_id
        FROM event_credits UNION ALL SELECT NULL,user_id,legacy_kind,actor_id
        FROM standalone_contributions WHERE legacy_kind IS NOT NULL""")
    for row in await conn.execute_fetchall("""SELECT kind FROM contribution_origins
        UNION SELECT kind FROM stat_corrections WHERE kind!='player' AND kind NOT LIKE 'type:%'"""):
        kind = row["kind"]
        type_id = await contribution_type_for(conn, kind)
        await conn.execute(
            """INSERT OR IGNORE INTO contribution_grants
            SELECT o.event_id,o.user_id,?,o.actor_id FROM contribution_origins o
            JOIN events e ON e.id=o.event_id WHERE o.kind=?""",
            (type_id, kind),
        )
        await conn.execute(
            """INSERT OR IGNORE INTO standalone_contributions(user_id,type_id,actor_id)
            SELECT user_id,?,actor_id FROM contribution_origins
            WHERE event_id IS NULL AND kind=?""",
            (type_id, kind),
        )
    await conn.execute("DELETE FROM standalone_contributions WHERE legacy_kind IS NOT NULL")
    await conn.execute("DELETE FROM event_credits")


STAT_EVENTS = """
WITH activity(event_id,kind) AS (
    SELECT event_id,'player' FROM attendance WHERE user_id=:user AND status='present'
    UNION SELECT g.event_id,coalesce(t.legacy_key,'type:' || t.id)
        FROM contribution_grants g JOIN contribution_types t ON t.id=g.type_id WHERE g.user_id=:user
    UNION SELECT a.event_id,'organizer' FROM event_assignees a JOIN events linked
        ON linked.id=a.event_id LEFT JOIN event_closures c ON c.event_id=a.event_id
    WHERE a.user_id=:user AND (linked.discord_id IS NULL
        OR c.closed_at IS NOT NULL OR linked.native_completed)
), entries AS (
    SELECT a.event_id,a.kind FROM activity a
    WHERE EXISTS (
        SELECT 1 FROM event_groups eg JOIN groups g ON g.id=eg.group_id
        WHERE eg.event_id=a.event_id AND g.archived=0
    ) AND NOT EXISTS (
        SELECT 1 FROM stat_corrections c
        WHERE c.user_id=:user AND c.event_id=a.event_id AND c.kind=a.kind AND c.included=0
    )
    UNION
    SELECT event_id,kind FROM stat_corrections WHERE user_id=:user AND included=1
)
SELECT e.id,e.title,e.starts,en.kind,
  (SELECT json_group_array(json_object('id',g.id,'name',g.name))
    FROM event_groups eg JOIN groups g ON g.id=eg.group_id
    WHERE eg.event_id=e.id AND g.archived=0) AS groups
FROM entries en JOIN events e ON e.id=en.event_id
WHERE e.state='done' AND e.archived=0 AND EXISTS (SELECT 1 FROM event_groups m
 JOIN groups g ON g.id=m.group_id WHERE m.event_id=e.id AND g.side='MEM' AND g.archived=0)
ORDER BY e.starts DESC,e.id DESC,en.kind
"""


async def contribution_reputation(conn, uid, actor, kind, event_id, present, key):
    from .attendance import recompute
    from .reputation import apply_rule_in

    now = int(time.time())
    source = f"contribution:{kind}:{event_id or 0}"
    if present and key:
        await apply_rule_in(
            conn,
            (uid,),
            actor,
            key,
            "community",
            "Назначение вклада",
            now,
            event_id=event_id,
            source=source,
        )
    elif not present:
        mapped = await fetch_one(
            conn, "SELECT legacy_key FROM contribution_types WHERE id=?", (kind,)
        )
        original = (
            f"contribution:{mapped['legacy_key']}:{event_id or 0}"
            if mapped and mapped["legacy_key"]
            else source
        )
        changed = await conn.execute(
            "UPDATE reputation_actions SET voided_at=?,voided_by=?,void_reason=? "
            "WHERE user_id=? AND source_key IN (?,?) AND voided_at IS NULL",
            (now, actor, "Назначение вклада снято", uid, source, original),
        )
        if changed.rowcount:
            await recompute(conn, uid, now)


class Profiles:
    def __init__(self, db, attendance, timezone):
        self.db, self.attendance, self.timezone = db, attendance, timezone

    async def snapshot(self, user_id):
        from .moderation import public_history

        activities = await self.db.rows(STAT_EVENTS, {"user": user_id})
        preference = await self.db.one(
            "SELECT group_ids FROM preferences WHERE user_id=?", (user_id,)
        )
        chosen = set(json.loads(preference["group_ids"])) if preference else None
        events = {}
        group_map = {}
        types = await self.db.rows("SELECT id,name,emoji,legacy_key FROM contribution_types")
        labels = CONTRIBUTIONS | {
            (t["legacy_key"] or f"type:{t['id']}"): f"{t['emoji']} {t['name']}".strip()
            for t in types
        }
        counts = dict.fromkeys(labels, 0)
        for row in activities:
            entry = events.setdefault(
                row["id"], {k: row[k] for k in ("id", "title", "starts")} | {"roles": []}
            )
            entry["roles"].append(row["kind"])
            entry["groups"] = json.loads(row["groups"])
            group_map.update((g["id"], g["name"]) for g in entry["groups"])
            counts[row["kind"]] = counts.get(row["kind"], 0) + 1
        for grant in await self.db.rows(
            "SELECT type_id,legacy_key AS legacy_kind FROM standalone_contributions s "
            "JOIN contribution_types t ON s.type_id=t.id WHERE user_id=?",
            (user_id,),
        ):
            key = grant["legacy_kind"] or f"type:{grant['type_id']}"
            counts[key] = counts.get(key, 0) + 1
        if chosen is not None:
            events = {
                eid: event
                for eid, event in events.items()
                if any(group["id"] in chosen for group in event["groups"])
            }
            for event in events.values():
                event["groups"] = [g for g in event["groups"] if g["id"] in chosen]
        characters = await self.db.rows(
            "SELECT id,name,emoji,story,quote,status,revision FROM characters "
            "WHERE user_id=? ORDER BY id",
            (user_id,),
        )
        achievements = await self.db.rows(
            """SELECT c.id,c.name,c.emoji,g.granted_at FROM earned_awards g
            JOIN award_catalog c ON c.id=g.id WHERE g.user_id=?
            ORDER BY g.granted_at DESC,c.id DESC""",
            (user_id,),
        )
        kudos = await self.db.rows(
            "SELECT author_id,rowid AS id,message,day FROM kudos WHERE user_id=? "
            "ORDER BY created DESC,author_id",
            (user_id,),
        )
        return {
            "user_id": user_id,
            "reputation": await self.attendance.reputation(user_id),
            "public_violations": (await public_history(self.db, user_id))[:960],
            "counts": counts,
            "labels": labels,
            "events": list(events.values()),
            "all_groups": sorted(group_map.items(), key=lambda item: item[1].casefold()),
            "chosen": sorted(chosen) if chosen is not None else None,
            "characters": characters,
            "achievements": achievements,
            "kudos": kudos,
        }

    async def groups(self, user_id, page_ids, picked, *, all_groups):
        async with self.db.transaction() as conn:
            existing = await fetch_one(
                conn, "SELECT group_ids FROM preferences WHERE user_id=?", (user_id,)
            )
            before = set(json.loads(existing["group_ids"])) if existing else set(all_groups)
            after = (before - set(page_ids)) | set(picked)
            await conn.execute(
                "INSERT INTO preferences(user_id,group_ids) VALUES(?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET group_ids=excluded.group_ids",
                (user_id, json.dumps(sorted(after))),
            )

    async def show_all_groups(self, user_id):
        await self.db.write("DELETE FROM preferences WHERE user_id=?", (user_id,))

    async def character(
        self,
        user_id,
        name,
        emoji,
        story,
        *,
        edit=None,
        actor=None,
        quote=None,
        status=None,
        previous=None,
    ):
        name = clean_entry(name, NAME_LIMIT, "Имя персонажа")
        story = clean_entry(story, STORY_LIMIT, "Биография", optional=True)
        if not emoji or len(emoji) > 64:
            raise UserError("Укажи тотем персонажа.")
        if status is not None and status not in CHARACTER_STATUSES:
            raise UserError("Выбери статус персонажа.")
        if quote is not None:
            quote = clean_entry(quote, 240, "Цитата", optional=True)
        key = group_key(name)
        day = datetime.now(self.timezone).date().isoformat()
        actor = user_id if actor is None else actor
        async with self.db.transaction() as conn:
            before = (
                await fetch_one(
                    conn,
                    "SELECT * FROM characters WHERE user_id=? AND name_key=?",
                    (user_id, group_key(edit)),
                )
                if edit
                else None
            )
            if edit and not before:
                raise UserError("Персонаж с таким именем не найден.")
            duplicate = await fetch_one(
                conn, "SELECT id FROM characters WHERE user_id=? AND name_key=?", (user_id, key)
            )
            if duplicate and (not before or duplicate["id"] != before["id"]):
                raise UserError("У тебя уже есть персонаж с таким именем.")
            if before and before["status"] == "dead":
                raise UserError(DEAD_WARNING)
            if previous is not None and (
                not before or (before["id"], before["revision"]) != previous
            ):
                raise UserError("Персонаж изменился. Открой его карточку ещё раз.")
            values = (
                name,
                key,
                emoji,
                story,
                quote if quote is not None else (before or {}).get("quote", ""),
                status if status is not None else (before or {}).get("status", "alive"),
            )
            if before:
                char_id = before["id"]
                await conn.execute(
                    "UPDATE characters SET name=?,name_key=?,emoji=?,story=?,quote=?,status=?,"
                    "revision=revision+1 WHERE id=?",
                    (*values, char_id),
                )
                category = "edit"
            else:
                count = await fetch_one(
                    conn,
                    "SELECT count(*) AS n FROM character_creations WHERE user_id=? AND day=?",
                    (user_id, day),
                )
                if count["n"] >= 2:
                    raise UserError("Можно создать до двух персонажей за сутки.")
                char_id = await allocate_id(conn, "character")
                await conn.execute(
                    "INSERT INTO characters(id,user_id,name,name_key,emoji,story,quote,status) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (char_id, user_id, *values),
                )
                await conn.execute(
                    "INSERT INTO character_creations(user_id,day) VALUES(?,?)", (user_id, day)
                )
                category = "create"
            await record_change(
                conn,
                actor,
                category,
                "character." + category,
                "character",
                char_id,
                {"user_id": user_id, "before": before, "name": name},
            )
            return char_id

    async def remove_character(self, user_id, name, *, actor=None, reason=None):
        reason = clean_entry(reason or "", 240, "Причина", optional=actor is None)
        async with self.db.transaction() as conn:
            before = await fetch_one(
                conn,
                "SELECT * FROM characters WHERE user_id=? AND name_key=?",
                (user_id, group_key(name)),
            )
            if not before:
                raise UserError("Персонаж с таким именем не найден.")
            if before["status"] == "dead":
                raise UserError(DEAD_WARNING)
            await conn.execute("DELETE FROM characters WHERE id=?", (before["id"],))
            await record_change(
                conn,
                user_id if actor is None else actor,
                "delete",
                "character.delete",
                "character",
                before["id"],
                {"user_id": user_id, "before": before, "reason": reason},
            )

    async def event_credit(self, event_id, user_id, kind, actor, *, present):
        await self.event_credits_batch(event_id, (user_id,), kind, actor, present=present)

    async def event_credits_batch(
        self, event_id, users, kind, actor, *, present, reputation_rule=None
    ):
        if kind not in CONTRIBUTIONS or kind == "player":
            raise UserError("Выбери роль в команде события.")
        async with self.db.transaction() as conn:
            type_id = await contribution_type_for(conn, kind)
        await self.set_contributions(
            event_id, users, type_id, actor, present=present, reputation_rule=reputation_rule
        )

    async def set_contribution_type(
        self, name, emoji, actor, *, type_id=None, archived=False, expected=None
    ):
        name = clean_entry(name, 60, "Тип вклада")
        async with self.db.transaction() as conn:
            before = (
                await fetch_one(conn, "SELECT * FROM contribution_types WHERE id=?", (type_id,))
                if type_id
                else None
            )
            if type_id and (not before or before["archived"]):
                raise UserError("Тип вклада недоступен.")
            if expected is not None and (
                not before or any(before[k] != expected[k] for k in ("id", "name", "emoji"))
            ):
                raise UserError("Вклад уже изменён. Открой каталог заново.")
            key = group_key(name)
            if not archived and await fetch_one(
                conn,
                "SELECT 1 FROM contribution_types WHERE name_key=? AND archived=0 AND id IS NOT ?",
                (key, type_id),
            ):
                raise UserError("Такой тип уже существует.")
            if before:
                await conn.execute(
                    "UPDATE contribution_types SET name=?,name_key=?,emoji=?,archived=? WHERE id=?",
                    (name, key, emoji, int(archived), type_id),
                )
            else:
                cursor = await conn.execute(
                    "INSERT INTO contribution_types(name,name_key,emoji) VALUES(?,?,?)",
                    (name, key, emoji),
                )
                type_id = cursor.lastrowid
            category = "delete" if archived else "edit" if before else "create"
            await record_change(
                conn,
                actor,
                category,
                "contribution." + category,
                "contribution",
                type_id,
                {"before": before, "name": name},
            )
            return type_id

    async def standalone_contribution(self, conn, user_id, type_id, legacy, actor, present):
        if present:
            cursor = await conn.execute(
                "INSERT OR IGNORE INTO standalone_contributions"
                "(user_id,type_id,legacy_kind,actor_id) VALUES(?,?,?,?)",
                (user_id, type_id, legacy, actor),
            )
        else:
            cursor = await conn.execute(
                "DELETE FROM standalone_contributions "
                "WHERE user_id=? AND type_id IS ? AND legacy_kind IS ?",
                (user_id, type_id, legacy),
            )
        if cursor.rowcount:
            await record_change(
                conn,
                actor,
                "assign",
                "contribution.grant",
                "member",
                user_id,
                {"type_id": type_id, "legacy_kind": legacy, "present": present},
            )

        return bool(cursor.rowcount)

    async def set_contribution(self, event_id, user_id, type_id, actor, *, present):
        await self.set_contributions(event_id, (user_id,), type_id, actor, present=present)

    async def set_contributions(
        self, event_id, users, type_id, actor, *, present, reputation_rule=None
    ):
        async with self.db.transaction() as conn:
            if event_id is not None and present:
                event = await require_event(conn, event_id)
                if event["state"] != "done" or event["side"] != "MEM":
                    raise UserError("Для назначения нужно завершённое событие MEM.")
            kind = await fetch_one(
                conn, "SELECT id,archived FROM contribution_types WHERE id=?", (type_id,)
            )
            if not kind or present and kind["archived"]:
                raise UserError("Тип вклада недоступен.")
            for user_id in dict.fromkeys(users):
                if event_id is None:
                    changed = await self.standalone_contribution(
                        conn, user_id, type_id, None, actor, present
                    )
                    if changed:
                        await contribution_reputation(
                            conn,
                            user_id,
                            actor,
                            type_id,
                            None,
                            present,
                            reputation_rule,
                        )
                    continue
                if present:
                    cursor = await conn.execute(
                        "INSERT OR IGNORE INTO contribution_grants VALUES(?,?,?,?)",
                        (event_id, user_id, type_id, actor),
                    )
                else:
                    cursor = await conn.execute(
                        "DELETE FROM contribution_grants "
                        "WHERE event_id=? AND user_id=? AND type_id=?",
                        (event_id, user_id, type_id),
                    )
                if cursor.rowcount:
                    await contribution_reputation(
                        conn,
                        user_id,
                        actor,
                        type_id,
                        event_id,
                        present,
                        reputation_rule,
                    )
                    await record_change(
                        conn,
                        actor,
                        "assign",
                        "contribution.grant",
                        "member",
                        user_id,
                        {"event_id": event_id, "type_id": type_id, "present": present},
                    )

    async def correct_stat(self, event_id, user_id, kind, actor, included, reason):
        if kind not in CONTRIBUTIONS and not await self.db.one(
            "SELECT 1 FROM contribution_types WHERE 'type:'||id=? AND legacy_key IS NULL", (kind,)
        ):
            raise UserError("Неизвестный тип вклада.")
        reason = clean_entry(reason, 240, "Причина")
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            if event["state"] != "done":
                raise UserError("Для ручной правки нужно завершённое событие.")
            await conn.execute(
                "INSERT INTO stat_corrections"
                "(event_id,user_id,kind,included,actor_id,reason) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(event_id,user_id,kind) DO UPDATE "
                "SET included=excluded.included,actor_id=excluded.actor_id,reason=excluded.reason",
                (event_id, user_id, kind, int(included), actor, reason),
            )
            await record_change(
                conn,
                actor,
                "edit",
                "statistics.correct",
                "member",
                user_id,
                {"event_id": event_id, "kind": kind, "included": included, "reason": reason},
            )

    async def achievement(
        self, name, emoji, actor, *, achievement_id=None, archived=False, description=None
    ):
        name = clean_entry(name, ACHIEVEMENT_LIMIT, "Название")
        async with self.db.transaction() as conn:
            old = (
                await fetch_one(
                    conn, "SELECT * FROM achievements WHERE id=? AND archived=0", (achievement_id,)
                )
                if achievement_id
                else None
            )
            if achievement_id and not old:
                raise UserError("Ачивка недоступна.")
            key = group_key(name)
            if await fetch_one(
                conn,
                "SELECT id FROM achievements WHERE name_key=? AND id IS NOT ?",
                (key, achievement_id),
            ):
                raise UserError("Ачивка с таким названием уже есть.")
            if old:
                await conn.execute(
                    "UPDATE achievements SET name=?,name_key=?,emoji=?,archived=? WHERE id=?",
                    (name, key, emoji, int(archived), achievement_id),
                )
                category = "delete" if archived else "edit"
            else:
                cursor = await conn.execute(
                    "INSERT INTO achievements(name,name_key,emoji,created_by) VALUES(?,?,?,?)",
                    (name, key, emoji, actor),
                )
                achievement_id = cursor.lastrowid
                category = "create"
            await record_change(
                conn,
                actor,
                category,
                "achievement." + category,
                "achievement",
                achievement_id,
                {"before": old, "name": name},
            )
            if description is not None:
                await conn.execute(
                    "INSERT INTO award_details(award_id,description) VALUES(?,?) ON "
                    "CONFLICT(award_id) DO UPDATE SET description=excluded.description",
                    (achievement_id, description),
                )
            return achievement_id

    async def grant(self, name, user_id, actor):
        if not await self.grant_many(name, [user_id], actor):
            raise UserError("У участника уже есть эта ачивка.")

    async def grant_many(self, name, recipients, actor, *, achievement_id=None):
        users = sorted(set(recipients))
        if not 1 <= len(users) <= 25:
            raise UserError("Выбери от 1 до 25 участников.")
        async with self.db.transaction() as conn:
            column, value = (
                ("name_key", group_key(name)) if achievement_id is None else ("id", achievement_id)
            )
            row = await fetch_one(
                conn, f"SELECT * FROM achievements WHERE {column}=? AND archived=0", (value,)
            )
            if not row:
                raise UserError("Ачивка недоступна.")
            added = 0
            now = int(time.time())
            for uid in users:
                cur = await conn.execute(
                    "INSERT OR IGNORE INTO achievement_grants"
                    "(achievement_id,user_id,actor_id,granted_at) "
                    "VALUES(?,?,?,?)",
                    (row["id"], uid, actor, now),
                )
                if cur.rowcount:
                    added += 1
                    await enqueue(
                        conn,
                        f"achievement:{row['id']}:{uid}",
                        "achievement",
                        row["id"],
                        uid,
                        name=row["name"],
                        emoji=row["emoji"],
                    )
            return added

    async def revoke_achievement(self, achievement_id, user_id, actor, reason):
        reason = clean_entry(reason, 240, "Причина")
        async with self.db.transaction() as conn:
            old = await fetch_one(
                conn,
                "SELECT * FROM achievement_grants WHERE achievement_id=? AND user_id=?",
                (achievement_id, user_id),
            )
            if not old:
                raise UserError("У участника нет этой ачивки.")
            await conn.execute(
                "DELETE FROM achievement_grants WHERE achievement_id=? AND user_id=?",
                (achievement_id, user_id),
            )
            # A later grant gets its own DM. Do not deliver a revoked, still queued award.
            await conn.execute(
                "UPDATE jobs SET key=key||':revoked:'||id, "
                "status=CASE WHEN status IN ('queued','blocked') THEN 'skipped' ELSE status END "
                "WHERE key=?",
                (f"achievement:{achievement_id}:{user_id}",),
            )
            await record_change(
                conn,
                actor,
                "assign",
                "achievement.revoke",
                "member",
                user_id,
                {"achievement_id": achievement_id, "reason": reason},
            )

    async def star(self, user_id, author, message, *, now=None):
        if user_id == author:
            raise UserError("Звёздочку можно подарить другому участнику.")
        message = clean_entry(message, KUDOS_LIMIT, "Подпись")
        now = int(time.time()) if now is None else now
        day = datetime.fromtimestamp(now, self.timezone).date().isoformat()
        async with self.db.transaction() as conn:
            if await fetch_one(
                conn,
                "SELECT 1 FROM kudos WHERE author_id=? AND user_id=? AND created>?",
                (author, user_id, now - 3 * 86400),
            ):
                raise UserError("Одному участнику можно дарить звезду раз в 72 часа.")
            if await fetch_one(
                conn,
                "SELECT 1 FROM kudos WHERE author_id=? AND created>? LIMIT 1 OFFSET 4",
                (author, now - 86400),
            ):
                raise UserError("Вы уже подарили пять звёзд за последние 24 часа.")
            cur = await conn.execute(
                "INSERT INTO kudos(user_id,author_id,day,message,created) VALUES(?,?,?,?,?)",
                (user_id, author, day, message, now),
            )
            await enqueue(
                conn,
                f"star:gift:{cur.lastrowid}",
                "star",
                0,
                user_id,
                message=message,
                actor=author,
            )

    async def request(self, requester, owner, channel_id):
        if requester == owner:
            raise UserError("Свой профиль можно открыть через /профиль показать.")
        now = int(time.time())
        async with self.db.transaction() as conn:
            pending = await fetch_one(
                conn,
                "SELECT 1 FROM requests WHERE requester=? AND owner=? "
                "AND expires>? AND state='pending' LIMIT 1",
                (requester, owner, now),
            )
            if pending:
                raise UserError("По этому участнику уже есть открытый запрос.")
            recent = await fetch_one(
                conn,
                "SELECT count(*) AS n FROM requests WHERE requester=? AND expires>?",
                (requester, now + DAY - 3600),
            )
            if recent["n"] >= 5:
                raise UserError("Лимит — пять запросов за час.")
            cur = await conn.execute(
                "INSERT INTO requests(requester,owner,channel_id,expires) VALUES(?,?,?,?)",
                (requester, owner, channel_id, now + DAY),
            )
            request_id = cur.lastrowid
            await enqueue(conn, f"profile-request:{request_id}", "request", request_id, owner)
            return request_id

    async def make_public_card(self, snapshot, *, conn=None):
        # Keep the information the person actually agreed to publish.
        public = {
            key: value for key, value in snapshot.items() if key not in ("all_groups", "chosen")
        }
        for section, limit in (
            ("characters", 5),
            ("events", 10),
            ("achievements", 10),
            ("kudos", 5),
        ):
            public[section] = public[section][:limit]
        public["counts"] = dict(list((k, v) for k, v in public["counts"].items() if v)[:5])
        public["reputation"] = {
            key: value
            for key, value in public["reputation"].items()
            if key in ("score", "strikes", "blocked_until")
        }
        sql = "INSERT INTO public_cards(user_id,snapshot,created) VALUES(?,?,?)"
        args = (snapshot["user_id"], json.dumps(public, ensure_ascii=False), int(time.time()))
        if conn is None:
            return await self.db.write(sql, args)
        return (await conn.execute(sql, args)).lastrowid

    async def answer(self, request_id, owner, *, consent, card=None, snapshot=None):
        now = int(time.time())
        async with self.db.transaction() as conn:
            row = await fetch_one(
                conn,
                "SELECT * FROM requests WHERE id=? AND owner=? AND state='pending' AND expires>?",
                (request_id, owner, now),
            )
            if not row:
                raise UserError("Этот запрос уже закрыт или устарел.")
            if consent and snapshot is not None:
                card = await self.make_public_card(snapshot, conn=conn)
            await conn.execute(
                "UPDATE requests SET state=? WHERE id=?",
                ("approved" if consent else "declined", request_id),
            )
            await enqueue(
                conn,
                f"profile-answer:{request_id}",
                "share" if consent else "declined",
                request_id,
                row["requester"],
                card=card,
                owner=owner,
                channel=row["channel_id"],
            )
