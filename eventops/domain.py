import json
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

EVENT_STATES = {
    "draft": "Черновик",
    "planning": "Подготовка",
    "ready": "Готово",
    "live": "Идёт",
    "done": "Завершено",
    "canceled": "Отменено",
}
TASK_STATES = {"todo": "⬜", "doing": "🔧", "blocked": "⛔", "done": "✅"}


class UserError(Exception):
    """A safe, actionable message for a Discord user."""


def clean(value: str, limit: int, label: str) -> str:
    value = " ".join(value.split())
    if not value or len(value) > limit:
        raise UserError(f"{label}: от 1 до {limit} символов.")
    return value


def parse_time(value: str, tz: ZoneInfo, *, end_of_day=False) -> int:
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        raise UserError("Дата: 2026-11-28 или 2026-11-28 19:00; можно с UTC offset.") from None
    if len(value.strip()) == 10:
        parsed = datetime.combine(parsed.date(), time.min)
        if end_of_day:
            parsed += timedelta(days=1)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
        # Reject nonexistent/ambiguous wall times rather than silently shifting an event.
        back = datetime.fromtimestamp(parsed.timestamp(), tz)
        if back.replace(tzinfo=None) != parsed.replace(tzinfo=None):
            raise UserError("Такого местного времени нет из-за перевода часов. Укажи UTC offset.")
        if parsed.utcoffset() != parsed.replace(fold=1).utcoffset():
            raise UserError("Время неоднозначно из-за перевода часов. Укажи UTC offset.")
    return int(parsed.timestamp())


def date_range(start: str | None, end: str | None, tz: ZoneInfo):
    now = datetime.now(tz)
    a = (
        parse_time(start, tz)
        if start
        else int(datetime.combine(now.date(), time.min, tz).timestamp())
    )
    b = (
        parse_time(end, tz, end_of_day=True)
        if end
        else int((datetime.fromtimestamp(a, tz) + timedelta(days=30)).timestamp())
    )
    if b <= a:
        raise UserError("Конец диапазона должен быть позже начала.")
    return a, b


async def audit(conn, event_id, actor, action, detail):
    await conn.execute(
        "INSERT INTO audit(event_id,actor_id,action,detail) VALUES(?,?,?,?)",
        (event_id, actor, action, json.dumps(detail, ensure_ascii=False)),
    )


async def fetch_one(conn, sql, args):
    cursor = await conn.execute(sql, args)
    row = await cursor.fetchone()
    return dict(row) if row else None


async def require_event(conn, event_id):
    row = await fetch_one(conn, "SELECT * FROM events WHERE id=? AND archived=0", (event_id,))
    if not row:
        raise UserError("Событие не найдено или архивировано.")
    return row


async def require_task(conn, task_id):
    row = await fetch_one(conn, "SELECT * FROM tasks WHERE id=? AND archived=0", (task_id,))
    if not row:
        raise UserError("Задача не найдена или удалена.")
    await require_event(conn, row["event_id"])
    return row


async def validate_dependencies(conn, event_id):
    rows = await conn.execute_fetchall(
        "SELECT id,parent_id,depends_on FROM tasks WHERE event_id=? AND archived=0", (event_id,)
    )
    graph = {row["id"]: [] for row in rows}
    for row in rows:
        if row["parent_id"]:
            graph[row["parent_id"]].append(row["id"])
        if row["depends_on"]:
            graph[row["id"]].append(row["depends_on"])
    indegree = dict.fromkeys(graph, 0)
    for edges in graph.values():
        for target in edges:
            indegree[target] += 1
    queue = [key for key, value in indegree.items() if value == 0]
    visited = 0
    while queue:
        node = queue.pop()
        visited += 1
        for target in graph[node]:
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    if visited != len(graph):
        raise UserError("Зависимость создаёт цикл: эти задачи никогда не смогут завершиться.")


class Planner:
    def __init__(self, db):
        self.db = db

    async def create_event(self, title, starts, ends, group, owner, actor, *, open_end=False):
        title, group = clean(title, 120, "Название"), clean(group, 60, "Группа")
        if ends <= starts:
            raise UserError("Конец события должен быть позже начала.")
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                "INSERT INTO events(title,starts,ends,group_name,owner_id,open_end) "
                "VALUES(?,?,?,?,?,?)",
                (title, starts, ends, group, owner, int(open_end)),
            )
            await audit(
                conn,
                cur.lastrowid,
                actor,
                "event.create",
                {
                    "title": title,
                    "starts": starts,
                    "ends": ends,
                    "group_name": group,
                    "owner_id": owner,
                },
            )
            return cur.lastrowid

    async def edit_event(self, event_id, actor, **changes):
        allowed = {"title", "starts", "ends", "group_name", "owner_id", "state"}
        if not changes or set(changes) - allowed:
            raise UserError("Не указаны допустимые изменения.")
        async with self.db.transaction() as conn:
            old = await require_event(conn, event_id)
            new = old | changes
            new["title"] = clean(new["title"], 120, "Название")
            new["group_name"] = clean(new["group_name"], 60, "Группа")
            if "ends" in changes:
                new["open_end"] = 0
            elif new["open_end"] and "starts" in changes:
                new["ends"] = new["starts"] + 1
            if new["ends"] <= new["starts"]:
                raise UserError("Конец события должен быть позже начала.")
            if new["state"] not in EVENT_STATES:
                raise UserError("Неизвестный статус события.")
            native_stage = (
                old["discord_id"]
                and "state" in changes
                and (
                    old["state"] not in ("draft", "planning", "ready")
                    or new["state"] not in ("draft", "planning", "ready")
                )
            )
            if old["discord_id"] and (set(changes) & {"title", "starts", "ends"} or native_stage):
                raise UserError(
                    "Название, даты, запуск и завершение связанного события "
                    "меняй в Discord → События."
                )
            if changes.get("state") in ("ready", "done"):
                pending = await fetch_one(
                    conn,
                    "SELECT id FROM tasks WHERE event_id=? AND archived=0 "
                    "AND state!='done' LIMIT 1",
                    (event_id,),
                )
                if pending:
                    raise UserError(
                        f"Сначала закрой задачу #{pending['id']} и остальные открытые задачи."
                    )
            await conn.execute(
                "UPDATE events SET title=?,starts=?,ends=?,group_name=?,owner_id=?,state=? "
                ",open_end=? WHERE id=?",
                tuple(
                    new[k]
                    for k in (
                        "title",
                        "starts",
                        "ends",
                        "group_name",
                        "owner_id",
                        "state",
                        "open_end",
                    )
                )
                + (event_id,),
            )
            await audit(
                conn,
                event_id,
                actor,
                "event.edit",
                {k: {"was": old[k], "now": new[k]} for k in changes},
            )

    async def archive_event(self, event_id, actor):
        async with self.db.transaction() as conn:
            old = await require_event(conn, event_id)
            await conn.execute("UPDATE events SET archived=1 WHERE id=?", (event_id,))
            await audit(conn, event_id, actor, "event.archive", {"title": old["title"]})

    async def list_events(self, starts, ends, *, private, group=None):
        sql = (
            "SELECT * FROM events WHERE archived=0 AND starts<? "
            "AND (ends>? OR (open_end=1 AND state='live'))"
        )
        args = [ends, starts]
        if not private:
            sql += " AND state IN ('planning','ready','live')"
        if group and private:
            sql += " AND group_name=?"
            args.append(group)
        return await self.db.rows(sql + " ORDER BY starts,id", args)

    async def add_task(self, event_id, title, owner, parent, dependency, actor, *, deadline=None):
        title = clean(title, 160, "Задача")
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            if event["state"] in ("done", "canceled") and not event["discord_id"]:
                raise UserError("Событие закрыто. Сначала верни его в подготовку.")
            depth = 0
            current = parent
            while current:
                task = await require_task(conn, current)
                if task["event_id"] != event_id:
                    raise UserError("Родительская задача должна быть из этого события.")
                if task["state"] == "done":
                    raise UserError("Сначала открой завершённую родительскую задачу.")
                current = task["parent_id"]
                depth += 1
                if depth >= 4:
                    raise UserError(
                        "Максимум 4 уровня задач: дальше чек-лист превращается в лабиринт."
                    )
            if dependency:
                task = await require_task(conn, dependency)
                if task["event_id"] != event_id:
                    raise UserError("Зависимость должна быть из этого события.")
                # Depending on an ancestor deadlocks parent completion.
                current = parent
                while current:
                    if current == dependency:
                        raise UserError("Подзадача не может зависеть от своего родителя.")
                    current = (await require_task(conn, current))["parent_id"]
            cur = await conn.execute(
                "INSERT INTO tasks(event_id,parent_id,title,owner_id,depends_on,deadline) "
                "VALUES(?,?,?,?,?,?)",
                (event_id, parent, title, owner, dependency, deadline),
            )
            await validate_dependencies(conn, event_id)
            await audit(
                conn,
                event_id,
                actor,
                "task.create",
                {
                    "task": cur.lastrowid,
                    "title": title,
                    "owner": owner,
                    "parent": parent,
                    "depends_on": dependency,
                    "deadline": deadline,
                },
            )
            # New work invalidates the previous readiness decision.
            if event["state"] == "ready":
                await conn.execute("UPDATE events SET state='planning' WHERE id=?", (event_id,))
                await audit(conn, event_id, actor, "event.reopen", {"reason": "Новая задача"})
            return cur.lastrowid

    async def change_task(
        self, task_id, actor, *, state=None, problem=None, owner=..., title=None, deadline=...
    ):
        async with self.db.transaction() as conn:
            old = await require_task(conn, task_id)
            event = await require_event(conn, old["event_id"])
            if event["state"] in ("done", "canceled") and not event["discord_id"]:
                raise UserError("Событие закрыто. Сначала открой его.")
            new = dict(old)
            if state:
                if state not in TASK_STATES:
                    raise UserError("Неизвестный статус задачи.")
                new["state"] = state
                new["problem"] = clean(problem or "", 800, "Причина") if state == "blocked" else ""
            if title is not None:
                new["title"] = clean(title, 160, "Задача")
            if owner is not ...:
                new["owner_id"] = owner
            if new["state"] in ("doing", "done") and old["depends_on"]:
                dependency = await require_task(conn, old["depends_on"])
                if dependency["state"] != "done":
                    raise UserError(f"Сначала выполни зависимость #{dependency['id']}.")
            if new["state"] == "done":
                children = await fetch_one(
                    conn,
                    """WITH RECURSIVE sub(id,state) AS (
                      SELECT id,state FROM tasks WHERE parent_id=? AND archived=0
                      UNION ALL SELECT t.id,t.state FROM tasks t JOIN sub s ON t.parent_id=s.id
                      WHERE t.archived=0)
                      SELECT id FROM sub WHERE state!='done' LIMIT 1""",
                    (task_id,),
                )
                if children:
                    raise UserError(f"Сначала закрой подзадачу #{children['id']}.")
            if old["state"] == "done" and new["state"] != "done":
                dependent = await fetch_one(
                    conn,
                    "SELECT id FROM tasks WHERE depends_on=? AND archived=0 "
                    "AND state IN ('done','doing') LIMIT 1",
                    (task_id,),
                )
                if dependent:
                    raise UserError(
                        f"Сначала верни зависимую задачу #{dependent['id']} в открытые."
                    )
                current = old["parent_id"]
                while current:
                    parent = await require_task(conn, current)
                    if parent["state"] == "done":
                        raise UserError(f"Сначала открой родительскую задачу #{current}.")
                    current = parent["parent_id"]
            if deadline is not ...:
                new["deadline"] = deadline
            fields = ("state", "problem", "owner_id", "title", "deadline")
            await conn.execute(
                "UPDATE tasks SET state=?,problem=?,owner_id=?,title=?,deadline=? WHERE id=?",
                tuple(new[k] for k in fields) + (task_id,),
            )
            await audit(
                conn,
                old["event_id"],
                actor,
                "task.edit",
                {
                    "task": task_id,
                    **{k: {"was": old[k], "now": new[k]} for k in fields if old[k] != new[k]},
                },
            )
            if new["state"] != "done" and event["state"] == "ready":
                await conn.execute("UPDATE events SET state='planning' WHERE id=?", (event["id"],))
                await audit(conn, event["id"], actor, "event.reopen", {"reason": "Открыта задача"})

    async def remove_task(self, task_id, actor):
        async with self.db.transaction() as conn:
            task = await require_task(conn, task_id)
            rows = await conn.execute_fetchall(
                """WITH RECURSIVE sub(id) AS (SELECT ? UNION ALL
                 SELECT t.id FROM tasks t JOIN sub s ON t.parent_id=s.id WHERE t.archived=0)
                 SELECT id FROM sub""",
                (task_id,),
            )
            ids = {r[0] for r in rows}
            for item in ids:
                deps = await conn.execute_fetchall(
                    "SELECT id FROM tasks WHERE depends_on=? AND archived=0", (item,)
                )
                if any(r[0] not in ids for r in deps):
                    raise UserError(
                        "От этой задачи/подзадачи зависят другие задачи. Сначала убери их."
                    )
            await conn.executemany("UPDATE tasks SET archived=1 WHERE id=?", [(i,) for i in ids])
            await audit(conn, task["event_id"], actor, "task.archive", {"tasks": sorted(ids)})

    async def note(self, event_id, actor, text):
        text = clean(text, 1500, "Заметка")
        async with self.db.transaction() as conn:
            await require_event(conn, event_id)
            await audit(conn, event_id, actor, "note", {"text": text})

    async def tasks(self, event_id):
        return await self.db.rows(
            "SELECT * FROM tasks WHERE event_id=? AND archived=0 ORDER BY id", (event_id,)
        )

    async def sync_native(self, native):
        """Import/update native event metadata; never resurrect archived planner entries."""
        states = {
            "scheduled": "planning",
            "active": "live",
            "completed": "done",
            "canceled": "canceled",
        }
        async with self.db.transaction() as conn:
            old = await fetch_one(conn, "SELECT * FROM events WHERE discord_id=?", (native["id"],))
            stage = states[native["status"]]
            if (
                old
                and native["status"] == "scheduled"
                and old["state"] in ("draft", "planning", "ready")
            ):
                stage = old["state"]
            values = (
                native["title"][:120],
                native["starts"],
                native["ends"],
                stage,
                int(native.get("open_end", False)),
            )
            if old:
                changed = any(
                    old[k] != v
                    for k, v in zip(
                        ("title", "starts", "ends", "state", "open_end"), values, strict=True
                    )
                )
                if changed:
                    await conn.execute(
                        "UPDATE events SET title=?,starts=?,ends=?,state=?,open_end=? WHERE id=?",
                        values + (old["id"],),
                    )
                    await audit(conn, old["id"], None, "discord.update", native)
                return old["id"]
            cur = await conn.execute(
                "INSERT INTO events(title,starts,ends,state,open_end,discord_id) "
                "VALUES(?,?,?,?,?,?)",
                values + (native["id"],),
            )
            await audit(conn, cur.lastrowid, None, "discord.import", native)
            return cur.lastrowid
