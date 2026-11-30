import json
import re
import time
from datetime import datetime
from unicodedata import category

from .attendance import DAY
from .community_db import enqueue
from .domain import UserError, clean_entry, fetch_one, group_key, require_event

CONTRIBUTIONS = {
    "player": "Участник",
    "organizer": "Организатор",
    "mapper": "Маппер",
    "actor": "Актёр",
    "other": "Другой вклад",
}
NAME_LIMIT = 50
STORY_LIMIT = 350
ACHIEVEMENT_LIMIT = 60
KUDOS_LIMIT = 120
CUSTOM_EMOJI = re.compile(r"<a?:[a-zA-Z0-9_]{2,32}:(\d{15,22})>")


def checked_emoji(emoji, guild):
    emoji = emoji.strip()
    custom = CUSTOM_EMOJI.fullmatch(emoji)
    if custom:
        match = next((item for item in guild.emojis if item.id == int(custom[1])), None)
        if match and match.available:
            return str(match)
    elif (
        1 <= len(emoji) <= 16
        and any(category(ch) == "So" or ch == "\u20e3" for ch in emoji)
        and all(
            category(ch) in {"So", "Sk", "Mn", "Me"}
            or ch == "\u200d"
            or ("\U000e0020" <= ch <= "\U000e007f")
            or (emoji.endswith("\u20e3") and ch in "0123456789#*")
            for ch in emoji
        )
    ):
        return emoji
    raise UserError("Выбери эмодзи Unicode или эмодзи с этого сервера.")


STAT_EVENTS = """
WITH activity(event_id,kind) AS (
    SELECT event_id,'player' FROM profiles.attendance WHERE user_id=:user AND status='present'
    UNION SELECT event_id,kind FROM profiles.event_credits WHERE user_id=:user
    UNION SELECT a.event_id,'organizer' FROM event_assignees a JOIN events linked
        ON linked.id=a.event_id LEFT JOIN profiles.event_closures c ON c.event_id=a.event_id
    WHERE a.user_id=:user AND (linked.discord_id IS NULL OR c.closed_at IS NOT NULL OR EXISTS (
        SELECT 1 FROM audit log WHERE log.event_id=a.event_id
        AND log.action IN ('discord.import','discord.update')
        AND json_extract(log.detail,'$.status')='completed'
    ))
), entries AS (
    SELECT a.event_id,a.kind FROM activity a
    WHERE EXISTS (
        SELECT 1 FROM event_groups eg JOIN groups g ON g.id=eg.group_id
        WHERE eg.event_id=a.event_id AND g.archived=0
    ) AND NOT EXISTS (
        SELECT 1 FROM profiles.stat_corrections c
        WHERE c.user_id=:user AND c.event_id=a.event_id AND c.kind=a.kind AND c.included=0
    )
    UNION
    SELECT event_id,kind FROM profiles.stat_corrections WHERE user_id=:user AND included=1
)
SELECT e.id,e.title,e.starts,en.kind,
  (SELECT json_group_array(json_object('id',g.id,'name',g.name))
    FROM event_groups eg JOIN groups g ON g.id=eg.group_id
    WHERE eg.event_id=e.id AND g.archived=0) AS groups
FROM entries en JOIN events e ON e.id=en.event_id
WHERE e.state='done' AND e.archived=0
ORDER BY e.starts DESC,e.id DESC,en.kind
"""


class Profiles:
    def __init__(self, db, attendance, timezone):
        self.db, self.attendance, self.timezone = db, attendance, timezone

    async def snapshot(self, user_id):
        activities = await self.db.rows(STAT_EVENTS, {"user": user_id})
        preference = await self.db.one(
            "SELECT group_ids FROM profiles.preferences WHERE user_id=?", (user_id,)
        )
        chosen = set(json.loads(preference["group_ids"])) if preference else None
        events = {}
        group_map = {}
        counts = dict.fromkeys(CONTRIBUTIONS, 0)
        for row in activities:
            entry = events.setdefault(
                row["id"], {k: row[k] for k in ("id", "title", "starts")} | {"roles": []}
            )
            entry["roles"].append(row["kind"])
            entry["groups"] = json.loads(row["groups"])
            group_map.update((g["id"], g["name"]) for g in entry["groups"])
            counts[row["kind"]] += 1
        if chosen is not None:
            events = {
                eid: event
                for eid, event in events.items()
                if any(group["id"] in chosen for group in event["groups"])
            }
            for event in events.values():
                event["groups"] = [g for g in event["groups"] if g["id"] in chosen]
        characters = await self.db.rows(
            "SELECT name,emoji,story FROM profiles.characters WHERE user_id=? ORDER BY id",
            (user_id,),
        )
        achievements = await self.db.rows(
            "SELECT a.name,a.emoji,g.actor_id,g.granted_at FROM profiles.achievement_grants g "
            "JOIN profiles.achievements a ON a.id=g.achievement_id "
            "WHERE g.user_id=? ORDER BY g.granted_at DESC,a.id DESC",
            (user_id,),
        )
        kudos = await self.db.rows(
            "SELECT author_id,message,day FROM profiles.kudos WHERE user_id=? "
            "ORDER BY created DESC,author_id",
            (user_id,),
        )
        return {
            "user_id": user_id,
            "reputation": await self.attendance.reputation(user_id),
            "counts": counts,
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
                conn, "SELECT group_ids FROM profiles.preferences WHERE user_id=?", (user_id,)
            )
            before = set(json.loads(existing["group_ids"])) if existing else set(all_groups)
            after = (before - set(page_ids)) | set(picked)
            await conn.execute(
                "INSERT INTO profiles.preferences(user_id,group_ids) VALUES(?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET group_ids=excluded.group_ids",
                (user_id, json.dumps(sorted(after))),
            )

    async def show_all_groups(self, user_id):
        await self.db.write("DELETE FROM profiles.preferences WHERE user_id=?", (user_id,))

    async def character(self, user_id, name, emoji, story):
        name = clean_entry(name, NAME_LIMIT, "Имя персонажа")
        story = clean_entry(story, STORY_LIMIT, "История", optional=True)
        async with self.db.transaction() as conn:
            count = await fetch_one(
                conn,
                "SELECT count(*) AS total FROM profiles.characters WHERE user_id=?",
                (user_id,),
            )
            key = group_key(name)
            existing = await fetch_one(
                conn,
                "SELECT 1 FROM profiles.characters WHERE user_id=? AND name_key=?",
                (user_id, key),
            )
            if count["total"] >= 12 and not existing:
                raise UserError("В анкете помещается 12 персонажей.")
            await conn.execute(
                "INSERT INTO profiles.characters(user_id,name,name_key,emoji,story) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(user_id,name_key) DO UPDATE SET name=excluded.name,"
                "emoji=excluded.emoji,story=excluded.story",
                (user_id, name, key, emoji, story),
            )

    async def remove_character(self, user_id, name):
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                "DELETE FROM profiles.characters WHERE user_id=? AND name_key=?",
                (user_id, group_key(name)),
            )
            if not cur.rowcount:
                raise UserError("Персонаж с таким именем не найден.")

    async def event_credit(self, event_id, user_id, kind, actor, *, present):
        if kind not in CONTRIBUTIONS or kind == "player":
            raise UserError("Выбери роль в команде события.")
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            grouped = await fetch_one(
                conn, "SELECT 1 FROM event_groups WHERE event_id=? LIMIT 1", (event_id,)
            )
            if event["state"] != "done" or not grouped:
                raise UserError("Нужно завершённое событие в группе.")
            if present:
                await conn.execute(
                    "INSERT OR IGNORE INTO profiles.event_credits(event_id,user_id,kind,actor_id) "
                    "VALUES(?,?,?,?)",
                    (event_id, user_id, kind, actor),
                )
            else:
                await conn.execute(
                    "DELETE FROM profiles.event_credits WHERE event_id=? AND user_id=? AND kind=?",
                    (event_id, user_id, kind),
                )

    async def correct_stat(self, event_id, user_id, kind, actor, included, reason):
        if kind not in CONTRIBUTIONS:
            raise UserError("Неизвестный тип вклада.")
        reason = clean_entry(reason, 240, "Причина")
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            if event["state"] != "done":
                raise UserError("Для ручной правки нужно завершённое событие.")
            await conn.execute(
                "INSERT INTO profiles.stat_corrections"
                "(event_id,user_id,kind,included,actor_id,reason) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(event_id,user_id,kind) DO UPDATE "
                "SET included=excluded.included,actor_id=excluded.actor_id,reason=excluded.reason",
                (event_id, user_id, kind, int(included), actor, reason),
            )

    async def achievement(self, name, emoji, actor):
        name = clean_entry(name, ACHIEVEMENT_LIMIT, "Название")
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                "INSERT OR IGNORE INTO profiles.achievements(name,name_key,emoji,created_by) "
                "VALUES(?,?,?,?)",
                (name, group_key(name), emoji, actor),
            )
            if not cur.rowcount:
                raise UserError("Достижение с таким названием уже есть.")
            return cur.lastrowid

    async def grant(self, name, user_id, actor):
        async with self.db.transaction() as conn:
            row = await fetch_one(
                conn, "SELECT * FROM profiles.achievements WHERE name_key=?", (group_key(name),)
            )
            if not row:
                raise UserError("Сначала создай достижение через /ачивка создать.")
            cur = await conn.execute(
                "INSERT OR IGNORE INTO profiles.achievement_grants(achievement_id,user_id,"
                "actor_id,granted_at) VALUES(?,?,?,?)",
                (row["id"], user_id, actor, int(time.time())),
            )
            if not cur.rowcount:
                raise UserError("У участника уже есть эта ачивка.")
            await enqueue(
                conn,
                f"achievement:{row['id']}:{user_id}",
                "achievement",
                row["id"],
                user_id,
                name=row["name"],
                emoji=row["emoji"],
                actor=actor,
            )

    async def star(self, user_id, author, message, *, now=None):
        if user_id == author:
            raise UserError("Звёздочку можно подарить другому участнику.")
        message = clean_entry(message, KUDOS_LIMIT, "Подпись")
        now = int(time.time()) if now is None else now
        day = datetime.fromtimestamp(now, self.timezone).date().isoformat()
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                "INSERT OR IGNORE INTO profiles.kudos(user_id,author_id,day,message,created) "
                "VALUES(?,?,?,?,?)",
                (user_id, author, day, message, now),
            )
            if not cur.rowcount:
                raise UserError("Сегодня ты уже подарил звёздочку. Следующая доступна завтра.")
            await enqueue(
                conn, f"star:{author}:{day}", "star", 0, user_id, message=message, actor=author
            )

    async def request(self, requester, owner, channel_id):
        if requester == owner:
            raise UserError("Свою анкету можно открыть через /профиль показать.")
        now = int(time.time())
        async with self.db.transaction() as conn:
            pending = await fetch_one(
                conn,
                "SELECT 1 FROM profiles.requests WHERE requester=? AND owner=? "
                "AND expires>? AND state='pending' LIMIT 1",
                (requester, owner, now),
            )
            if pending:
                raise UserError("По этому участнику уже есть открытый запрос.")
            recent = await fetch_one(
                conn,
                "SELECT count(*) AS n FROM profiles.requests WHERE requester=? AND expires>?",
                (requester, now + DAY - 3600),
            )
            if recent["n"] >= 5:
                raise UserError("Лимит — пять запросов за час.")
            cur = await conn.execute(
                "INSERT INTO profiles.requests(requester,owner,channel_id,expires) VALUES(?,?,?,?)",
                (requester, owner, channel_id, now + DAY),
            )
            request_id = cur.lastrowid
            await enqueue(conn, f"profile-request:{request_id}", "request", request_id, owner)
            return request_id

    async def make_public_card(self, snapshot):
        # Keep the information the person actually agreed to publish.
        public = {
            key: value for key, value in snapshot.items() if key not in ("all_groups", "chosen")
        }
        public["reputation"] = {
            key: value
            for key, value in public["reputation"].items()
            if key in ("score", "strikes", "blocked_until")
        }
        return await self.db.write(
            "INSERT INTO profiles.public_cards(user_id,snapshot,created) VALUES(?,?,?)",
            (snapshot["user_id"], json.dumps(public, ensure_ascii=False), int(time.time())),
        )

    async def answer(self, request_id, owner, *, consent, card=None):
        now = int(time.time())
        async with self.db.transaction() as conn:
            row = await fetch_one(
                conn,
                "SELECT * FROM profiles.requests WHERE id=? AND owner=? AND state='pending' "
                "AND expires>?",
                (request_id, owner, now),
            )
            if not row:
                raise UserError("Этот запрос уже закрыт или устарел.")
            await conn.execute(
                "UPDATE profiles.requests SET state=? WHERE id=?",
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
