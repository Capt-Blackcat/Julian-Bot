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
TASK_STATE_LABELS = {
    "todo": "В очереди",
    "doing": "В работе",
    "blocked": "Заблокирована",
    "done": "Готово",
}
MAX_SELECTED_MEMBERS = 25
MAX_TASK_DEPTH = 4
TASK_DESCRIPTION_LIMIT = 1500

EVENT_FIELDS = """
e.*, (SELECT group_concat(user_id) FROM event_assignees WHERE event_id=e.id) AS assignees
"""
TASK_FIELDS = """
t.*, (SELECT group_concat(user_id) FROM task_assignees WHERE task_id=t.id) AS assignees
"""


class UserError(Exception):
    """A safe, actionable message for a Discord user."""


def clean(value: str, limit: int, label: str) -> str:
    value = " ".join(value.split())
    if not value or len(value) > limit:
        raise UserError(f"{label}: от 1 до {limit} символов.")
    return value


def clean_entry(value, limit, label, *, optional=False):
    value = value.strip()
    if (not value and not optional) or len(value) > limit:
        hint = "Поле можно оставить пустым." if optional else "Нужен текст."
        raise UserError(f"{label}: до {limit} символов. {hint}")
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


async def audit(conn, event_id, actor, action, detail, *, task_id=None):
    await conn.execute(
        "INSERT INTO audit(event_id,actor_id,action,detail,task_id) VALUES(?,?,?,?,?)",
        (event_id, actor, action, json.dumps(detail, ensure_ascii=False), task_id),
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


async def require_related_task(conn, event_id, task_id, label):
    row = await require_task(conn, task_id)
    if row["event_id"] != event_id:
        raise UserError(f"{label} должна быть из этого события.")
    return row


def assignee_ids(row):
    return sorted(map(int, row["assignees"].split(","))) if row["assignees"] else []


def normalize_people(value):
    if isinstance(value, int):
        value = [value]
    people = sorted(set(value or ()))
    if len(people) > MAX_SELECTED_MEMBERS:
        raise UserError(f"За раз можно выбрать до {MAX_SELECTED_MEMBERS} человек.")
    return people


async def write_assignees(conn, kind, item_id, people):
    # 'kind' is set by the planner, never from a Discord argument.
    await conn.execute(f"DELETE FROM {kind}_assignees WHERE {kind}_id=?", (item_id,))
    await conn.executemany(
        f"INSERT INTO {kind}_assignees({kind}_id,user_id) VALUES(?,?)",
        [(item_id, user_id) for user_id in people],
    )


async def read_assignees(conn, kind, item_id):
    rows = await conn.execute_fetchall(
        f"SELECT user_id FROM {kind}_assignees WHERE {kind}_id=? ORDER BY user_id",
        (item_id,),
    )
    return [row["user_id"] for row in rows]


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
    parents = {row["id"]: row["parent_id"] for row in rows}
    for row in rows:
        parent = row["parent_id"]
        for _ in range(MAX_TASK_DEPTH - 1):
            if parent is None:
                break
            parent = parents[parent]
        if parent is not None:
            raise UserError(f"Максимум {MAX_TASK_DEPTH} уровня задач, дальше будет лабиринт.")


class Planner:
    def __init__(self, db):
        self.db = db

    async def create_event(self, title, starts, ends, group, owner, actor, *, open_end=False):
        title, group = clean(title, 120, "Название"), clean(group, 60, "Группа")
        people = normalize_people(owner)
        if ends <= starts:
            raise UserError("Конец события должен быть позже начала.")
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                "INSERT INTO events(title,starts,ends,group_name,owner_id,open_end) "
                "VALUES(?,?,?,?,?,?)",
                (title, starts, ends, group, next(iter(people), None), int(open_end)),
            )
            await write_assignees(conn, "event", cur.lastrowid, people)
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
                    "assignees": people,
                },
            )
            return cur.lastrowid

    async def edit_event(self, event_id, actor, *, assignees=..., **changes):
        if assignees is not ...:
            changes["owner_id"] = assignees
        allowed = {"title", "starts", "ends", "group_name", "owner_id", "state"}
        if not changes or set(changes) - allowed:
            raise UserError("Не указаны допустимые изменения.")
        async with self.db.transaction() as conn:
            old = await require_event(conn, event_id)
            new = old | changes
            people = normalize_people(changes["owner_id"]) if "owner_id" in changes else None
            if people is not None:
                new["owner_id"] = next(iter(people), None)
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
            detail = {k: {"was": old[k], "now": new[k]} for k in changes if k != "owner_id"}
            if people is not None:
                previous = await read_assignees(conn, "event", event_id)
                await write_assignees(conn, "event", event_id, people)
                detail["assignees"] = {"was": previous, "now": people}
            await audit(conn, event_id, actor, "event.edit", detail)

    async def archive_event(self, event_id, actor):
        async with self.db.transaction() as conn:
            old = await require_event(conn, event_id)
            await conn.execute("UPDATE events SET archived=1 WHERE id=?", (event_id,))
            await audit(conn, event_id, actor, "event.archive", {"title": old["title"]})

    async def list_events(self, starts, ends, *, private, group=None):
        sql = (
            f"SELECT {EVENT_FIELDS} FROM events AS e WHERE archived=0 AND starts<? "
            "AND (ends>? OR (open_end=1 AND state='live'))"
        )
        args = [ends, starts]
        if not private:
            sql += " AND state IN ('planning','ready','live')"
        if group and private:
            sql += " AND group_name=?"
            args.append(group)
        return await self.db.rows(sql + " ORDER BY starts,id", args)

    async def all_events(self):
        return await self.db.rows(
            f"SELECT {EVENT_FIELDS} FROM events AS e WHERE archived=0 ORDER BY starts,id"
        )

    async def event(self, event_id):
        return await self.db.one(
            f"SELECT {EVENT_FIELDS} FROM events AS e WHERE id=? AND archived=0", (event_id,)
        )

    async def add_task(
        self, event_id, title, owner, parent, dependency, actor, *, deadline=None, description=""
    ):
        title = clean(title, 160, "Задача")
        description = clean_entry(description, TASK_DESCRIPTION_LIMIT, "Описание", optional=True)
        people = normalize_people(owner)
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            if event["state"] in ("done", "canceled") and not event["discord_id"]:
                raise UserError("Событие закрыто. Сначала верни его в подготовку.")
            if parent is not None:
                task = await require_related_task(conn, event_id, parent, "Родительская задача")
                if task["state"] == "done":
                    raise UserError("Сначала открой завершённую родительскую задачу.")
            if dependency is not None:
                await require_related_task(conn, event_id, dependency, "Зависимость")
            cur = await conn.execute(
                "INSERT INTO tasks("
                "event_id,parent_id,title,owner_id,depends_on,deadline,description) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    event_id,
                    parent,
                    title,
                    next(iter(people), None),
                    dependency,
                    deadline,
                    description,
                ),
            )
            await write_assignees(conn, "task", cur.lastrowid, people)
            await validate_dependencies(conn, event_id)
            await audit(
                conn,
                event_id,
                actor,
                "task.create",
                {
                    "task": cur.lastrowid,
                    "title": title,
                    "assignees": people,
                    "parent": parent,
                    "depends_on": dependency,
                    "deadline": deadline,
                    "description": description,
                },
                task_id=cur.lastrowid,
            )
            # New work invalidates the previous readiness decision.
            if event["state"] == "ready":
                await conn.execute("UPDATE events SET state='planning' WHERE id=?", (event_id,))
                await audit(conn, event_id, actor, "event.reopen", {"reason": "Новая задача"})
            return cur.lastrowid

    async def change_task(
        self,
        task_id,
        actor,
        *,
        state=None,
        problem=None,
        owner=...,
        title=None,
        description=None,
        deadline=...,
        parent=...,
        dependency=...,
        tags=(),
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
                new["problem"] = (
                    clean_entry(problem or "", 800, "Причина") if state == "blocked" else ""
                )
            if title is not None:
                new["title"] = clean(title, 160, "Задача")
            if description is not None:
                new["description"] = clean_entry(
                    description, TASK_DESCRIPTION_LIMIT, "Описание", optional=True
                )
            if deadline is not ...:
                new["deadline"] = deadline
            if owner is not ...:
                people = normalize_people(owner)
                new["owner_id"] = next(iter(people), None)
            if parent is not ...:
                if parent is not None:
                    target = await require_related_task(
                        conn, event["id"], parent, "Родительская задача"
                    )
                    if target["state"] == "done" and new["state"] != "done":
                        raise UserError(f"Сначала открой родительскую задачу #{parent}.")
                new["parent_id"] = parent
            if dependency is not ...:
                if dependency is not None:
                    await require_related_task(conn, event["id"], dependency, "Зависимость")
                new["depends_on"] = dependency
            if new["state"] in ("doing", "done") and new["depends_on"] is not None:
                target = await require_task(conn, new["depends_on"])
                if target["state"] != "done":
                    raise UserError(f"Сначала выполни зависимость #{target['id']}.")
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
                current = new["parent_id"]
                while current:
                    parent = await require_task(conn, current)
                    if parent["state"] == "done":
                        raise UserError(f"Сначала открой родительскую задачу #{current}.")
                    current = parent["parent_id"]
            fields = (
                "state",
                "problem",
                "owner_id",
                "title",
                "deadline",
                "description",
                "parent_id",
                "depends_on",
            )
            await conn.execute(
                "UPDATE tasks SET state=?,problem=?,owner_id=?,title=?,deadline=?,description=?,"
                "parent_id=?,depends_on=? WHERE id=?",
                tuple(new[k] for k in fields) + (task_id,),
            )
            if (old["parent_id"], old["depends_on"]) != (new["parent_id"], new["depends_on"]):
                await validate_dependencies(conn, event["id"])
            detail = {
                "task": task_id,
                **{
                    k: {"was": old[k], "now": new[k]}
                    for k in fields
                    if k != "owner_id" and old[k] != new[k]
                },
            }
            if owner is not ...:
                previous = await read_assignees(conn, "task", task_id)
                if previous != people:
                    await write_assignees(conn, "task", task_id, people)
                    detail["assignees"] = {"was": previous, "now": people}
            action = "task.edit"
            if state == "blocked":
                action = "task.block"
                detail.update(task_title=new["title"], text=new["problem"])
                if tags:
                    detail["tags"] = normalize_people(tags)
            if len(detail) > 1:
                await audit(conn, old["event_id"], actor, action, detail, task_id=task_id)
            if new["state"] != "done" and event["state"] == "ready":
                await conn.execute("UPDATE events SET state='planning' WHERE id=?", (event["id"],))
                await audit(conn, event["id"], actor, "event.reopen", {"reason": "Открыта задача"})
            return new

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
            await audit(
                conn,
                task["event_id"],
                actor,
                "task.archive",
                {"tasks": sorted(ids)},
                task_id=task_id,
            )

    async def note(self, event_id, actor, text, *, tags=(), task_id=None):
        text = clean_entry(text, 1500, "Заметка")
        detail = {"text": text}
        if tags:
            detail["tags"] = normalize_people(tags)
        async with self.db.transaction() as conn:
            await require_event(conn, event_id)
            if task_id is not None:
                task = await require_related_task(conn, event_id, task_id, "Задача")
                detail.update(task=task_id, task_title=task["title"])
            await audit(conn, event_id, actor, "note", detail, task_id=task_id)
        return text

    async def tasks(self, event_id):
        return await self.db.rows(
            f"SELECT {TASK_FIELDS} FROM tasks AS t WHERE event_id=? AND archived=0 ORDER BY id",
            (event_id,),
        )

    async def task(self, task_id):
        return await self.db.one(
            f"SELECT {TASK_FIELDS},e.title AS event_title,p.title AS parent_title,"
            "d.title AS dependency_title FROM tasks AS t "
            "JOIN events AS e ON e.id=t.event_id LEFT JOIN tasks AS p ON p.id=t.parent_id "
            "LEFT JOIN tasks AS d ON d.id=t.depends_on "
            "WHERE t.id=? AND t.archived=0 AND e.archived=0",
            (task_id,),
        )

    async def assigned_tasks(self, user_id):
        return await self.db.rows(
            "SELECT t.*,e.title AS event_title FROM task_assignees AS a "
            "JOIN tasks AS t ON t.id=a.task_id JOIN events AS e ON e.id=t.event_id "
            "WHERE a.user_id=? AND t.archived=0 AND e.archived=0 "
            "ORDER BY t.state='done', t.deadline IS NULL, t.deadline, t.id",
            (user_id,),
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
