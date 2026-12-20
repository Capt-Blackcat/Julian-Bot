import json
from datetime import UTC, datetime, time, timedelta
from unicodedata import normalize
from uuid import uuid4
from zoneinfo import ZoneInfo

from .reminder_intervals import normalize_offsets

EVENT_STATES = {
    "draft": "В планах",
    "planning": "В работе",
    "ready": "В работе",
    "live": "В работе",
    "done": "Завершено",
    "canceled": "Отменено",
}
TASK_STATES = {
    "blocked": "⚠️",
    "todo": "⬜",
    "doing": "🔧",
    "done": "✅",
    "completed": "✅",
    "canceled": "✕",
}
TASK_STATE_LABELS = {
    "todo": "В очереди",
    "doing": "В работе",
    "done": "Завершено",
    "completed": "Завершено",
    "canceled": "Отменено",
    "blocked": "Проблема",
}


def event_stage(state):
    return "planning" if state in ("ready", "live") else state


def task_stage(row):
    if row.get("conclusion") == "canceled":
        return "canceled"
    if row.get("problem"):
        return "blocked"
    return row["conclusion"] or row["state"]


MAX_SELECTED_MEMBERS = 25
MAX_TASK_DEPTH = 4
TASK_DESCRIPTION_LIMIT = 1500
EVENT_TITLE_LIMIT = 120
EVENT_DESCRIPTION_LIMIT = 1000
NATIVE_EVENT_FIELDS = ("title", "description", "starts", "ends")
EVENT_SIDE = (
    "(SELECT g.side FROM event_groups eg JOIN groups g ON g.id=eg.group_id "
    "WHERE eg.event_id=e.id AND g.archived=0 LIMIT 1)"
)

EVENT_FIELDS = f"""
e.*, {EVENT_SIDE} AS side,
(SELECT min(group_id) FROM event_groups WHERE event_id=e.id) AS group_no,
(SELECT g.name FROM event_groups eg JOIN groups g ON g.id=eg.group_id
 WHERE eg.event_id=e.id ORDER BY eg.group_id LIMIT 1) AS group_name,
(SELECT group_concat(user_id) FROM event_assignees WHERE event_id=e.id) AS assignees,
(SELECT json_group_array(name) FROM (
 SELECT g.name FROM event_groups m JOIN groups g ON g.id=m.group_id
 WHERE m.event_id=e.id ORDER BY g.name_key
)) AS group_names,
(SELECT json_group_array(group_id) FROM event_groups WHERE event_id=e.id) AS group_ids
"""
EVENT_ORDER = (
    "starts IS NOT NULL, starts IS NULL AND deadline IS NULL, COALESCE(starts,deadline),id"
)
TASK_GROUP = """(SELECT min(group_id) FROM event_groups WHERE event_id=t.event_id) AS group_no,
(SELECT g.name FROM event_groups eg JOIN groups g ON g.id=eg.group_id
 WHERE eg.event_id=t.event_id ORDER BY eg.group_id LIMIT 1) AS group_name"""
TASK_FIELDS = f"""
t.*, {TASK_GROUP},
(SELECT group_concat(user_id) FROM task_assignees WHERE task_id=t.id) AS assignees,
(SELECT json_group_object(user_id,assigned_by) FROM task_assignees WHERE task_id=t.id)
 AS assignments
"""


ENTRY_NAMES = {"meet": "мит", "project": "проект", "event": "событие"}
ENTRY_GENITIVE = {"meet": "мита", "project": "проекта", "event": "события"}


def task_code(task, side="ADM"):
    letters = "".join(c for c in (task["group_name"] or "").upper() if c.isalpha())[:3]
    return f"{side}-{task['group_no']}{letters}-{task['id']}"


def entry_kind(event):
    return (
        "project"
        if event["project"]
        else "meet"
        if event["side"] == "ADM" or event.get("mem_meeting")
        else "event"
    )


def active_task(task):
    return (
        task["state"] != "done"
        and task.get("conclusion") not in ("completed", "canceled")
        and task.get("parent_state") not in ("done", "canceled")
    )


def task_filter_stage(task):
    stage = task_stage(task)
    return {"todo": "draft", "doing": "planning", "completed": "done"}.get(stage, stage)


class UserError(Exception):
    """A safe, actionable message for a Discord user."""


def clean(value: str, limit: int, label: str) -> str:
    value = " ".join(value.split())
    if not value or len(value) > limit:
        raise UserError(f"{label}: от 1 до {limit} символов.")
    return value


def group_key(name):
    return normalize("NFC", " ".join(name.split()).casefold())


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


def changed_event_details(event, changes):
    details = {}
    if "title" in changes:
        details["title"] = clean(changes["title"], EVENT_TITLE_LIMIT, "Название")
    if "description" in changes:
        details["description"] = clean_entry(
            changes["description"], EVENT_DESCRIPTION_LIMIT, "Описание"
        )
    if "starts" in changes or "ends" in changes:
        start = changes.get("starts", event["starts"])
        previous_end = None if event["open_end"] else event["ends"]
        if (
            "starts" in changes
            and start is not None
            and previous_end is not None
            and start >= previous_end
        ):
            previous_end = start + event["ends"] - event["starts"]
        end = changes.get("ends", previous_end)
        if start is None:
            if changes.get("ends") is not None:
                raise UserError("Чтобы указать окончание, сначала задай начало.")
            end = None
        if end is not None and end <= start:
            raise UserError("Конец события должен быть позже начала.")
        details.update(
            starts=start,
            ends=end if end is not None or start is None else start + 1,
            open_end=int(end is None),
        )
    return {key: value for key, value in details.items() if value != event[key]}


async def allocate_id(conn, kind):
    row = await fetch_one(
        conn,
        "UPDATE entity_sequences SET last_id=last_id+1 WHERE kind=? RETURNING last_id",
        (kind,),
    )
    return row["last_id"]


async def record_change(conn, actor, category, operation, kind, object_id, detail):
    await conn.execute(
        "INSERT INTO changes(correlation,guild_id,actor_id,category,operation,object_type,"
        "object_id,revision,detail) SELECT ?,i.guild_id,?,?,?,?,?,"
        "(SELECT COALESCE(max(revision),0)+1 FROM changes WHERE object_type=? AND object_id=?),? "
        "FROM instance i WHERE i.id=1",
        (
            uuid4().hex,
            actor,
            category,
            operation,
            kind,
            object_id,
            kind,
            object_id,
            json.dumps(detail, ensure_ascii=False),
        ),
    )


async def audit(conn, event_id, actor, action, detail, *, task_id=None):
    cursor = await conn.execute(
        "INSERT INTO audit(event_id,actor_id,action,detail,task_id) VALUES(?,?,?,?,?)",
        (event_id, actor, action, json.dumps(detail, ensure_ascii=False), task_id),
    )
    verb = action.rsplit(".", 1)[-1]
    category = {
        "create": "create",
        "import": "create",
        "archive": "delete",
        "remove": "delete",
        "cancel": "finish",
        "complete": "finish",
        "restore": "restore",
        "announce": "publish",
        "block": "status",
        "status": "status",
    }.get(verb, "edit")
    if "state" in detail and verb == "edit":
        category = "status"
    elif "conclusion" in detail and verb == "edit":
        category = "finish"
    elif "assignees" in detail and verb == "edit":
        category = "assign"
    await record_change(
        conn, actor, category, action, "task" if task_id else "event", task_id or event_id, detail
    )
    return cursor.lastrowid if action in ("note", "task.block") else uuid4().hex


async def fetch_one(conn, sql, args):
    cursor = await conn.execute(sql, args)
    row = await cursor.fetchone()
    return dict(row) if row else None


async def require_event(conn, event_id, *, task_context=False):
    if event_id is not None and event_id < 0 and not task_context:
        raise UserError("Это список самостоятельных задач. Открой /с задачи.")
    row = await fetch_one(
        conn,
        f"SELECT e.*, {EVENT_SIDE} AS side FROM events e WHERE id=? AND archived=0",
        (event_id,),
    )
    if not row:
        raise UserError("Событие не найдено или архивировано.")
    return row


async def require_tasks_complete(conn, event_id):
    pending = await fetch_one(
        conn,
        "SELECT id FROM tasks WHERE event_id=? AND archived=0 AND state!='done' LIMIT 1",
        (event_id,),
    )
    if pending:
        raise UserError(f"Сначала закрой задачу #{pending['id']} и остальные открытые задачи.")


async def require_task(conn, task_id):
    row = await fetch_one(conn, "SELECT * FROM tasks WHERE id=? AND archived=0", (task_id,))
    if not row:
        raise UserError("Задача не найдена или удалена.")
    await require_event(conn, row["event_id"], task_context=True)
    return row


async def require_related_task(conn, event_id, task_id, label):
    row = await require_task(conn, task_id)
    if row["event_id"] != event_id:
        raise UserError(f"{label} должна быть из этого события.")
    return row


def assignee_ids(row):
    return sorted(map(int, row["assignees"].split(","))) if row["assignees"] else []


def role_ids(row):
    return json.loads(row.get("role_ids", "[]"))


async def member_roles(bot, uid):
    """Use current Discord membership before showing role-assigned work."""
    assigned = await bot.db.one(
        "SELECT 1 FROM tasks WHERE role_ids!='[]' AND archived=0 UNION ALL "
        "SELECT 1 FROM events WHERE role_ids!='[]' AND archived=0 LIMIT 1"
    )
    if not assigned:
        return []
    from .access import verified_member

    guild = bot.get_guild(bot.config.guild_id)
    member = await verified_member(guild, uid) if guild else None
    return [r.id for r in member.roles] if member else []


def assigned_member(row, member):
    return member.id in assignee_ids(row) or bool(
        set(role_ids(row)).intersection(role.id for role in getattr(member, "roles", ()))
    )


def audience_ids(guild, row):
    ids = set(assignee_ids(row))
    for role_id in role_ids(row):
        role = guild.get_role(role_id)
        if role and role_id != guild.id:
            ids.update(m.id for m in role.members if not m.bot)
    return sorted(ids)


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


async def update_task_assignees(conn, task_id, previous, people, actor):
    removed = sorted(set(previous).difference(people))
    added = sorted(set(people).difference(previous))
    if removed:
        await conn.executemany(
            "DELETE FROM task_assignees WHERE task_id=? AND user_id=?",
            [(task_id, user_id) for user_id in removed],
        )
        await conn.executemany(
            "DELETE FROM task_assignment_dm WHERE task_id=? AND user_id=?",
            [(task_id, user_id) for user_id in removed],
        )
    if added:
        await conn.executemany(
            "INSERT INTO task_assignees(task_id,user_id,assigned_by) VALUES(?,?,?)",
            [(task_id, user_id, actor) for user_id in added],
        )
        await conn.executemany(
            "INSERT OR IGNORE INTO task_assignment_dm(task_id,user_id,actor_id) VALUES(?,?,?)",
            [(task_id, user_id, actor) for user_id in added],
        )


async def queue_role_assignments(conn, task_id, actor, members):
    await conn.executemany(
        "INSERT OR IGNORE INTO task_assignment_dm(task_id,user_id,actor_id) VALUES(?,?,?)",
        [(task_id, uid, actor) for uid in members],
    )


async def read_assignees(conn, kind, item_id):
    rows = await conn.execute_fetchall(
        f"SELECT user_id FROM {kind}_assignees WHERE {kind}_id=? ORDER BY user_id",
        (item_id,),
    )
    return [row["user_id"] for row in rows]


async def require_dependency(conn, event_id, task_id):
    task = await require_task(conn, task_id)
    if task["event_id"] != event_id:
        for eid in (event_id, task["event_id"]):
            if (await require_event(conn, eid, task_context=True))["side"] != "ADM":
                raise UserError("Между проектами можно связывать только задачи ADM.")
    return task


async def validate_dependencies(conn, event_id):
    rows = await conn.execute_fetchall("SELECT id,parent_id,depends_on FROM tasks WHERE archived=0")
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


def encode_event_offsets(offsets):
    if offsets is None:
        return None
    try:
        return json.dumps(normalize_offsets(offsets))
    except ValueError as exc:
        raise UserError(str(exc)) from exc


async def notify_event_subscribers(conn, event_id, native_id, key, kind, payload):
    await conn.execute(
        "INSERT OR IGNORE INTO jobs(key,kind,subject_id,user_id,data) "
        "SELECT ?||user_id,?,?,user_id,? FROM interests WHERE event_id=? "
        "AND EXISTS (SELECT 1 FROM events e WHERE e.id=? "
        f"AND e.archived=0 AND {EVENT_SIDE}='MEM')",
        (key + ":", kind, event_id, json.dumps(payload, ensure_ascii=False), native_id, event_id),
    )


class Planner:
    def __init__(self, db):
        self.db = db

    async def create_event(
        self,
        title,
        starts,
        ends,
        group,
        owner,
        actor,
        *,
        open_end=False,
        description="",
        deadline=None,
        group_id=None,
        reminder_offsets=None,
        project=False,
        mem_meeting=False,
    ):
        reminder_offsets = encode_event_offsets(reminder_offsets)
        title = clean(title, EVENT_TITLE_LIMIT, "Название")
        group = clean(group, 60, "Группа") if group is not None else None
        description = clean_entry(description, EVENT_DESCRIPTION_LIMIT, "Описание")
        people = normalize_people(owner)
        if starts is None:
            if ends is not None:
                raise UserError("Чтобы указать окончание, сначала задай начало.")
            open_end = True
        elif ends is None:
            ends, open_end = starts + 1, True
        elif ends <= starts:
            raise UserError("Конец события должен быть позже начала.")
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                "INSERT INTO events(id,title,description,starts,ends,owner_id,open_end,"
                "deadline,creator_id,reminder_offsets) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    await allocate_id(conn, "event"),
                    title,
                    description,
                    starts,
                    ends,
                    next(iter(people), None),
                    int(open_end),
                    deadline,
                    actor,
                    reminder_offsets,
                ),
            )
            await write_assignees(conn, "event", cur.lastrowid, people)
            if group_id is not None:
                entry = await fetch_one(
                    conn, "SELECT id,name,side FROM groups WHERE id=? AND archived=0", (group_id,)
                )
            elif group:
                entry = await fetch_one(
                    conn,
                    "SELECT id,name,side FROM groups WHERE name_key=? AND archived=0",
                    (group_key(group),),
                )
            else:
                entry = None
            if not entry:
                raise UserError("Выбери существующую группу события.")
            await conn.execute(
                "INSERT INTO event_groups(event_id,group_id) VALUES(?,?)",
                (cur.lastrowid, entry["id"]),
            )
            if mem_meeting:
                if project or entry["side"] != "MEM":
                    raise UserError("Для мита MEM выбери группу MEM.")
                await conn.execute("UPDATE events SET mem_meeting=1 WHERE id=?", (cur.lastrowid,))
            if project:
                if (await require_event(conn, cur.lastrowid))["side"] != "ADM":
                    raise UserError("Для проекта задач нужна группа ADM.")
                await conn.execute("UPDATE events SET project=1 WHERE id=?", (cur.lastrowid,))
            groups = [entry["name"]]
            await audit(
                conn,
                cur.lastrowid,
                actor,
                "event.create",
                {
                    "title": title,
                    "description": description,
                    "starts": starts,
                    "ends": ends,
                    "deadline": deadline,
                    "groups": groups,
                    "project": project,
                    "assignees": people,
                    "reminder_offsets": json.loads(reminder_offsets) if reminder_offsets else None,
                },
            )
            return cur.lastrowid

    async def edit_event(
        self, event_id, actor, *, assignees=..., roles=..., lead=..., expected_team=None, **changes
    ):
        if assignees is not ...:
            changes["owner_id"] = assignees
        allowed = {*NATIVE_EVENT_FIELDS, "owner_id", "state", "deadline"}
        if (not changes and roles is ... and lead is ...) or set(changes) - allowed:
            raise UserError("Не указаны допустимые изменения.")
        async with self.db.transaction() as conn:
            old = await require_event(conn, event_id)
            if expected_team is not None and old["meeting_revision"] != expected_team:
                raise UserError("Состав или время изменились. Открой карточку заново.")
            if (
                "starts" in changes
                and changes["starts"] != old["starts"]
                and actor != (old["lead_id"] or old["creator_id"] or old["owner_id"])
                and await fetch_one(
                    conn, "SELECT 1 FROM meeting_sessions WHERE event_id=?", (event_id,)
                )
            ):
                raise UserError("Время разосланного мита меняет его организатор.")
            state = changes.get("state", old["state"])
            if state not in EVENT_STATES:
                raise UserError("Неизвестный статус события.")
            native_stage = (
                old["discord_id"]
                and "state" in changes
                and (
                    old["state"] not in ("draft", "planning", "ready")
                    or state not in ("draft", "planning", "ready")
                )
            )
            if native_stage:
                raise UserError("Запускай и заверши опубликованное событие в Discord → События.")
            if (
                old["discord_id"]
                and old["state"] != "canceled"
                and set(changes).intersection(NATIVE_EVENT_FIELDS)
            ):
                raise UserError("Данные связанного события нужно обновить одновременно в Discord.")
            new = old | changed_event_details(old, changes)
            new["state"] = state
            new["deadline"] = changes.get("deadline", old["deadline"])
            people = normalize_people(changes["owner_id"]) if "owner_id" in changes else None
            if people is not None:
                new["owner_id"] = next(iter(people), None)
            if changes.get("state") in ("ready", "done"):
                await require_tasks_complete(conn, event_id)
            fields = (
                *NATIVE_EVENT_FIELDS,
                "owner_id",
                "state",
                "open_end",
                "deadline",
            )
            detail = {
                k: {"was": old[k], "now": new[k]}
                for k in fields
                if k != "owner_id" and old[k] != new[k]
            }
            if roles is not ... and role_ids(old) != normalize_people(roles):
                await conn.execute(
                    "UPDATE events SET role_ids=? WHERE id=?",
                    (json.dumps(normalize_people(roles)), event_id),
                )
                detail["roles"] = {"was": role_ids(old), "now": normalize_people(roles)}
            if lead is not ... and lead != old["lead_id"]:
                if not lead or entry_kind(old) != "meet":
                    raise UserError("Организатор нужен для мита.")
                await conn.execute("UPDATE events SET lead_id=? WHERE id=?", (lead, event_id))
                detail["lead"] = {"was": old["lead_id"], "now": lead}
            if people is not None:
                previous = await read_assignees(conn, "event", event_id)
                if previous != people:
                    await write_assignees(conn, "event", event_id, people)
                    await conn.execute(
                        "UPDATE events SET meeting_revision=meeting_revision+1 WHERE id=?",
                        (event_id,),
                    )
                    detail["assignees"] = {"was": previous, "now": people}
            if detail.keys() & {"roles", "lead", "assignees"}:
                await conn.execute("DELETE FROM meeting_sessions WHERE event_id=?", (event_id,))
            if detail:
                await conn.execute(
                    "UPDATE events SET title=?,description=?,starts=?,ends=?,"
                    "owner_id=?,state=?,open_end=?,deadline=? WHERE id=?",
                    tuple(new[k] for k in fields) + (event_id,),
                )
                await audit(conn, event_id, actor, "event.edit", detail)

    async def add_group(self, name, side, *, actor, native_import=False):
        name = clean(name, 60, "Группа")
        if side not in ("ADM", "MEM") or (native_import and side != "MEM"):
            raise UserError("Выбери сторону ADM или MEM. Для импорта из Discord нужна группа MEM.")
        async with self.db.transaction() as conn:
            key = group_key(name)
            if await fetch_one(
                conn, "SELECT id FROM groups WHERE name_key=? AND archived=0", (key,)
            ):
                raise UserError("Группа с таким названием уже есть.")
            cursor = await conn.execute(
                "INSERT INTO groups(name,name_key,side) VALUES(?,?,?)", (name, key, side)
            )
            group_id = cursor.lastrowid
            if native_import:
                await conn.execute("UPDATE instance SET native_group_id=? WHERE id=1", (group_id,))
            await record_change(
                conn,
                actor,
                "create",
                "group.create",
                "group",
                group_id,
                {"name": name, "side": side, "native_import": native_import},
            )
            return {"id": group_id, "name": name, "side": side}

    async def groups(self, *, side=None):
        return await self.db.rows(
            "SELECT g.id,g.name,g.side,count(e.id) AS event_count FROM groups g "
            "LEFT JOIN event_groups m ON m.group_id=g.id "
            "LEFT JOIN events e ON e.id=m.event_id AND e.archived=0 AND e.id>0 "
            "WHERE g.archived=0 AND (? IS NULL OR g.side=?) GROUP BY g.id ORDER BY g.name_key",
            (side, side),
        )

    async def group(self, name):
        row = await self.db.one(
            "SELECT id,name,side FROM groups WHERE name_key=? AND archived=0", (group_key(name),)
        )
        if row is None:
            raise UserError("Группа не найдена. Список доступен через /с группа показать.")
        return row

    async def group_by_id(self, group_id):
        return await self.db.one(
            "SELECT id,name,side FROM groups WHERE id=? AND archived=0", (group_id,)
        )

    async def rename_group(self, group_id, name, *, actor):
        name = clean(name, 60, "Группа")
        key = group_key(name)
        async with self.db.transaction() as conn:
            current = await fetch_one(
                conn, "SELECT id,name,side FROM groups WHERE id=? AND archived=0", (group_id,)
            )
            if not current:
                raise UserError("Группа удалена.")
            if await fetch_one(
                conn,
                "SELECT id FROM groups WHERE name_key=? AND id!=? AND archived=0",
                (key, group_id),
            ):
                raise UserError("Группа с таким названием уже есть.")
            await conn.execute(
                "UPDATE groups SET name=?,name_key=? WHERE id=?", (name, key, group_id)
            )
            await record_change(
                conn,
                actor,
                "edit",
                "group.rename",
                "group",
                group_id,
                {"name": {"was": current["name"], "now": name}},
            )
        return name

    async def delete_group(self, group_id, *, actor):
        if group_id <= 0:
            raise UserError("Группа не найдена.")
        async with self.db.transaction() as conn:
            if await fetch_one(conn, "SELECT 1 FROM tasks WHERE event_id=?", (-group_id,)):
                raise UserError("Сначала перенеси самостоятельные задачи группы.")
            await conn.execute("DELETE FROM event_groups WHERE event_id=?", (-group_id,))
            await conn.execute("DELETE FROM events WHERE id=?", (-group_id,))
            orphan = await fetch_one(
                conn,
                "SELECT m.event_id FROM event_groups m WHERE m.group_id=? AND NOT EXISTS ("
                "SELECT 1 FROM event_groups other WHERE other.event_id=m.event_id "
                "AND other.group_id!=?) LIMIT 1",
                (group_id, group_id),
            )
            if orphan:
                raise UserError(
                    f"Это последняя группа события #{orphan['event_id']}. Сначала перенеси его."
                )
            row = await conn.execute(
                "UPDATE groups SET archived=1 WHERE id=? AND archived=0", (group_id,)
            )
            if not row.rowcount:
                raise UserError("Группа удалена.")
            native = await fetch_one(conn, "SELECT native_group_id FROM instance WHERE id=1", ())
            linked = [
                row[0]
                for row in await conn.execute_fetchall(
                    "SELECT event_id FROM event_groups WHERE group_id=? ORDER BY event_id",
                    (group_id,),
                )
            ]
            if len(linked) > 100:
                raise UserError("Сначала перенеси часть событий, связанных с группой.")
            await conn.execute("DELETE FROM event_groups WHERE group_id=?", (group_id,))
            await conn.execute(
                "UPDATE instance SET native_group_id=NULL WHERE native_group_id=?", (group_id,)
            )
            await record_change(
                conn,
                actor,
                "delete",
                "group.delete",
                "group",
                group_id,
                {"events": linked, "native_import": native["native_group_id"] == group_id},
            )

    async def event_group_ids(self, event_id):
        rows = await self.db.rows("SELECT group_id FROM event_groups WHERE event_id=?", (event_id,))
        return {row["group_id"] for row in rows}

    async def change_event_groups(self, event_id, actor, *, add=(), remove=(), moving=False):
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            catalogue = {
                row["id"]: row["name"]
                for row in await conn.execute_fetchall(
                    "SELECT id,name FROM groups WHERE archived=0 AND side=?", (event["side"],)
                )
            }
            current = {
                row["group_id"]
                for row in await conn.execute_fetchall(
                    "SELECT group_id FROM event_groups WHERE event_id=?", (event_id,)
                )
            }
            additions, removals = set(add), set(remove)
            if (additions | removals) - catalogue.keys():
                raise UserError("Группа не найдена. Открой список групп заново.")
            if moving and not removals <= current:
                raise UserError("Событие не состоит в исходной группе.")
            updated = (current - removals) | additions
            if not updated:
                raise UserError("Событию нужна хотя бы одна группа.")
            if current == updated:
                return
            await conn.executemany(
                "DELETE FROM event_groups WHERE event_id=? AND group_id=?",
                [(event_id, group) for group in current - updated],
            )
            await conn.executemany(
                "INSERT INTO event_groups(event_id,group_id) VALUES(?,?)",
                [(event_id, group) for group in updated - current],
            )
            await audit(
                conn,
                event_id,
                actor,
                "event.groups",
                {
                    "groups": {
                        "was": sorted(catalogue[g] for g in current),
                        "now": sorted(catalogue[g] for g in updated),
                    }
                },
            )

    async def archive_event(self, event_id, actor, *, unpublished_only=False):
        async with self.db.transaction() as conn:
            old = await require_event(conn, event_id)
            if unpublished_only and old["discord_id"]:
                raise UserError("Для публикации в Discord используй /с событие отменить.")
            if await fetch_one(
                conn,
                "SELECT 1 FROM tasks src JOIN tasks dst ON src.depends_on=dst.id "
                "JOIN events e ON e.id=src.event_id WHERE dst.event_id=? AND src.event_id!=? "
                "AND e.archived=0 AND src.archived=0 AND src.state!='done' "
                "LIMIT 1",
                (event_id, event_id),
            ):
                raise UserError(
                    "Задача другого проекта ждёт выполнения зависимости. Сначала сними связь."
                )
            await conn.execute("UPDATE events SET archived=1 WHERE id=?", (event_id,))
            await audit(conn, event_id, actor, "event.archive", {"title": old["title"]})

    async def cancel_event(self, event_id, actor):
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            if event["state"] == "canceled":
                return
            if event["state"] == "done":
                raise UserError("Событие уже завершено.")
            await conn.execute("UPDATE events SET state='canceled' WHERE id=?", (event_id,))
            if event["discord_id"]:
                from .attendance import hold_canceled_subscriptions

                await hold_canceled_subscriptions(
                    conn, event["discord_id"], event_id, int(datetime.now(UTC).timestamp())
                )
                await conn.execute(
                    "UPDATE role_events SET status='canceled' WHERE id=?", (event["discord_id"],)
                )
                await notify_event_subscribers(
                    conn,
                    event_id,
                    event["discord_id"],
                    f"event-cancelled:{event['discord_id']}",
                    "event_cancelled",
                    {"title": event["title"]},
                )
                await conn.execute("DELETE FROM interests WHERE event_id=?", (event["discord_id"],))
            await audit(conn, event_id, actor, "event.cancel", {"title": event["title"]})

    async def restore_canceled_event(self, event_id, actor):
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            if event["state"] != "canceled":
                raise UserError("Восстановить можно только отменённую карточку.")
            if await fetch_one(
                conn, "SELECT 1 FROM publication_requests WHERE event_id=?", (event_id,)
            ):
                raise UserError("Сначала сверь незавершённую публикацию через анонс события.")
            previous = event["discord_id"]
            if previous:
                await conn.execute("INSERT OR IGNORE INTO superseded_events VALUES(?)", (previous,))
                await conn.execute(
                    "UPDATE event_announcements SET status='skipped' WHERE native_id=? "
                    "AND status='pending'",
                    (previous,),
                )
            await conn.execute(
                "UPDATE events SET state='draft',discord_id=NULL WHERE id=?", (event_id,)
            )
            await audit(
                conn,
                event_id,
                actor,
                "event.reopen",
                {"state": {"was": "canceled", "now": "draft"}, "previous_discord_id": previous},
            )

    async def list_events(self, starts, ends, *, private, group=None, completed=None):
        sql = (
            f"SELECT {EVENT_FIELDS} FROM events AS e WHERE archived=0 AND starts<? "
            "AND (ends>? OR (open_end=1 AND state='live'))"
        )
        sql += " AND project=0"
        if completed is not None:
            sql += (
                " AND state IN ('done','canceled')"
                if completed
                else " AND state NOT IN ('done','canceled')"
            )
        args = [ends, starts]
        if not private:
            sql += f" AND {EVENT_SIDE}='MEM' AND state IN ('planning','ready','live')"
        if group and private:
            sql += (
                " AND EXISTS (SELECT 1 FROM event_groups m JOIN groups g ON g.id=m.group_id "
                "WHERE m.event_id=e.id AND g.name_key=?)"
            )
            args.append(group_key(group))
        return await self.db.rows(sql + " ORDER BY starts,id", args)

    async def all_events(self, *, group_id=None, limit=None):
        sql = f"SELECT {EVENT_FIELDS} FROM events AS e WHERE e.archived=0 AND e.id>0"
        args = ()
        if group_id is not None:
            sql += " AND EXISTS (SELECT 1 FROM event_groups WHERE event_id=e.id AND group_id=?)"
            args = (group_id,)
        order = f" ORDER BY {EVENT_ORDER}"
        if limit is not None:
            order += " LIMIT ?"
            args = (*args, limit)
        return await self.db.rows(sql + order, args)

    async def set_event_reminders(self, event_id, actor, offsets):
        encoded = encode_event_offsets(offsets)
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            before = event["reminder_offsets"]
            if before == encoded:
                return
            await conn.execute(
                "UPDATE events SET reminder_offsets=? WHERE id=?", (encoded, event_id)
            )
            revision = await audit(
                conn,
                event_id,
                actor,
                "event.reminders",
                {"was": json.loads(before) if before else None, "now": offsets},
            )
            if event["discord_id"] and event["state"] not in ("canceled", "done"):
                await notify_event_subscribers(
                    conn,
                    event_id,
                    event["discord_id"],
                    f"event-reminders:{revision}",
                    "event_edited",
                    {"reminders": True},
                )

    async def event(self, event_id):
        return await self.db.one(
            f"SELECT {EVENT_FIELDS} FROM events AS e WHERE id=? AND archived=0", (event_id,)
        )

    async def add_task(
        self,
        event_id,
        title,
        owner,
        parent,
        dependency,
        actor,
        *,
        deadline=None,
        description="",
        roles=(),
        notified_roles=(),
    ):
        title = clean(title, 160, "Задача")
        description = clean_entry(description, TASK_DESCRIPTION_LIMIT, "Описание", optional=True)
        people = normalize_people(owner)
        if len(people) + len(normalize_people(roles)) > MAX_SELECTED_MEMBERS:
            raise UserError("Выбери суммарно до 25 людей и ролей.")
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id, task_context=True)
            if event["state"] in ("done", "canceled") and not event["discord_id"]:
                raise UserError("Событие закрыто. Сначала верни его в подготовку.")
            if parent is not None:
                task = await require_related_task(conn, event_id, parent, "Родительская задача")
                if task["state"] == "done":
                    raise UserError("Сначала открой завершённую родительскую задачу.")
            if dependency is not None:
                await require_dependency(conn, event_id, dependency)
            cur = await conn.execute(
                "INSERT INTO tasks("
                "id,event_id,parent_id,title,owner_id,depends_on,deadline,description,creator_id) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    await allocate_id(conn, "task"),
                    event_id,
                    parent,
                    title,
                    next(iter(people), None),
                    dependency,
                    deadline,
                    description,
                    actor,
                ),
            )
            group = await fetch_one(
                conn,
                "SELECT g.id FROM groups g JOIN event_groups m ON m.group_id=g.id "
                "WHERE m.event_id=? AND g.archived=0 AND g.task_reminders IS NOT NULL "
                "ORDER BY g.id LIMIT 1",
                (event_id,),
            )
            if group:
                await conn.execute(
                    "UPDATE tasks SET reminder_mode='group',reminder_group=?,"
                    "reminders_enabled=1 WHERE id=?",
                    (group["id"], cur.lastrowid),
                )
            await conn.execute(
                "UPDATE tasks SET role_ids=? WHERE id=?",
                (json.dumps(normalize_people(roles)), cur.lastrowid),
            )
            await update_task_assignees(conn, cur.lastrowid, (), people, actor)
            await queue_role_assignments(conn, cur.lastrowid, actor, notified_roles)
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
                    "roles": normalize_people(roles),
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
        assigned_only=False,
        actor_roles=(),
        notified_roles=(),
        roles=...,
        related=...,
        expected=None,
    ):
        async with self.db.transaction() as conn:
            old = await require_task(conn, task_id)
            if expected is not None:
                current = await fetch_one(
                    conn,
                    "SELECT coalesce(max(revision),0) AS v FROM changes "
                    "WHERE object_type='task' AND object_id=?",
                    (task_id,),
                )
                if current["v"] != expected:
                    raise UserError("Задача изменилась. Обнови карточку.")
            if assigned_only:
                assigned = await fetch_one(
                    conn,
                    "SELECT 1 FROM task_assignees WHERE task_id=? AND user_id=?",
                    (task_id, actor),
                )
                if (
                    (not assigned and not set(actor_roles).intersection(role_ids(old)))
                    or state not in ("todo", "doing", "done", "completed", "blocked")
                    or (
                        title is not None
                        or description is not None
                        or tags
                        or any(
                            v is not ...
                            for v in (owner, roles, related, deadline, parent, dependency)
                        )
                    )
                ):
                    raise UserError("Действие недоступно.")
            event = await require_event(conn, old["event_id"], task_context=True)
            if event["state"] in ("done", "canceled") and not event["discord_id"]:
                raise UserError("Событие закрыто. Сначала открой его.")
            new = dict(old)
            if old["problem"] and state in ("doing", "done", "completed"):
                raise UserError("Сначала сними блокировку, вернув задачу в очередь.")
            if state == "blocked":
                if old["state"] == "done":
                    raise UserError("Сначала открой задачу.")
                new["problem"] = clean_entry(problem or "", 800, "Причина")
            elif state:
                if state not in TASK_STATES:
                    raise UserError("Неизвестный статус задачи.")
                new["conclusion"] = state if state in ("completed", "canceled") else None
                new["state"] = "done" if new["conclusion"] else state
                new["problem"] = ""
            if title is not None:
                new["title"] = clean(title, 160, "Задача")
            if description is not None:
                new["description"] = clean_entry(
                    description, TASK_DESCRIPTION_LIMIT, "Описание", optional=True
                )
            if deadline is not ...:
                new["deadline"] = deadline
            if roles is not ... or owner is not ...:
                direct = (
                    normalize_people(owner)
                    if owner is not ...
                    else await read_assignees(conn, "task", task_id)
                )
                groups = normalize_people(roles) if roles is not ... else role_ids(old)
                if len(direct) + len(groups) > MAX_SELECTED_MEMBERS:
                    raise UserError("Выбери суммарно до 25 людей и ролей.")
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
                    await require_dependency(conn, event["id"], dependency)
                new["depends_on"] = dependency
            if (
                new["state"] in ("doing", "done")
                and new["conclusion"] != "canceled"
                and new["depends_on"] is not None
            ):
                target = await require_task(conn, new["depends_on"])
                if target["state"] != "done" or target["conclusion"] == "canceled":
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
            if old["state"] == "done" and (
                new["state"] != "done" or new["conclusion"] == "canceled"
            ):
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
                "conclusion",
                "owner_id",
                "title",
                "deadline",
                "description",
                "parent_id",
                "depends_on",
            )
            await conn.execute(
                "UPDATE tasks SET state=?,problem=?,conclusion=?,owner_id=?,title=?,deadline=?,"
                "description=?,"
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
                    await update_task_assignees(conn, task_id, previous, people, actor)
                    detail["assignees"] = {"was": previous, "now": people}
            if roles is not ... and normalize_people(roles) != role_ids(old):
                previous_roles = role_ids(old)
                authors = json.loads(old["role_assigners"])
                assignments = {
                    rid: authors.get(str(rid), old["creator_id"])
                    if rid in previous_roles
                    else actor
                    for rid in groups
                }
                await conn.execute(
                    "UPDATE tasks SET role_ids=?,role_assigners=? WHERE id=?",
                    (json.dumps(groups), json.dumps(assignments), task_id),
                )
                detail["roles"] = {"was": previous_roles, "now": groups}
                await queue_role_assignments(conn, task_id, actor, notified_roles)
            if related is not ...:
                previous = sorted(
                    r[0]
                    for r in await conn.execute_fetchall(
                        "SELECT CASE WHEN first_id=? THEN second_id ELSE first_id END FROM "
                        "related_tasks "
                        "WHERE first_id=? OR second_id=?",
                        (task_id, task_id, task_id),
                    )
                )
                others = normalize_people(related)
                if old["id"] in others:
                    raise UserError("Нельзя связать задачу с собой.")
                if others != previous:
                    for tid in others:
                        await require_dependency(conn, event["id"], tid)
                    await conn.execute(
                        "DELETE FROM related_tasks WHERE first_id=? OR second_id=?",
                        (task_id, task_id),
                    )
                    await conn.executemany(
                        "INSERT INTO related_tasks VALUES(?,?)",
                        [sorted((task_id, tid)) for tid in others],
                    )
                    for tid in set(others) ^ set(previous):
                        target = await fetch_one(
                            conn, "SELECT event_id FROM tasks WHERE id=?", (tid,)
                        )
                        await audit(
                            conn,
                            target["event_id"],
                            actor,
                            "task.link",
                            {"related_task": task_id, "linked": tid in others},
                            task_id=tid,
                        )
                    detail["related"] = {"was": previous, "now": others}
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

    async def remove_task(self, task_id, actor, *, expected=None):
        async with self.db.transaction() as conn:
            if expected is not None:
                current = await fetch_one(
                    conn,
                    "SELECT coalesce(max(revision),0) AS v FROM changes "
                    "WHERE object_type='task' AND object_id=?",
                    (task_id,),
                )
                if current["v"] != expected:
                    raise UserError("Задача изменилась. Обнови карточку.")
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

    async def set_task_reminders(self, task_id, actor, enabled):
        async with self.db.transaction() as conn:
            task = await require_task(conn, task_id)
            if bool(task["reminders_enabled"]) == enabled:
                return
            await conn.execute(
                "UPDATE tasks SET reminders_enabled=? WHERE id=?", (enabled, task_id)
            )
            await audit(
                conn,
                task["event_id"],
                actor,
                "task.reminders",
                {"task": task_id, "reminder": "Включено" if enabled else "Выключено"},
                task_id=task_id,
            )

    async def note(self, event_id, actor, text, *, tags=(), task_id=None, posting=False):
        text = clean_entry(text, 1500, "Заметка")
        detail = {"text": text, "publication": "pending" if posting else "local"}
        if tags:
            detail["tags"] = normalize_people(tags)
        async with self.db.transaction() as conn:
            await require_event(conn, event_id, task_context=task_id is not None)
            if task_id is not None:
                task = await require_related_task(conn, event_id, task_id, "Задача")
                detail.update(task=task_id, task_title=task["title"])
            note_id = await audit(conn, event_id, actor, "note", detail, task_id=task_id)
        return note_id, text

    async def note_delivery(self, note_id, published):
        await self.db.write(
            "UPDATE audit SET detail=json_set(detail,'$.publication',?) "
            "WHERE id=? AND action='note' AND json_extract(detail,'$.publication')='pending'",
            ("posted" if published else "local", note_id),
        )

    async def delete_note(self, note_id, actor):
        async with self.db.transaction() as conn:
            note = await fetch_one(
                conn, "SELECT * FROM audit WHERE id=? AND action='note'", (note_id,)
            )
            if not note:
                raise UserError("Заметка не найдена. Номер указан в карточке.")
            state = json.loads(note["detail"]).get("publication")
            if state != "local":
                raise UserError("Удалить можно только заметку с пометкой «В карточке».")
            await audit(
                conn,
                note["event_id"],
                actor,
                "note.delete",
                {"note_id": note_id},
                task_id=note["task_id"],
            )
            await conn.execute("DELETE FROM audit WHERE id=?", (note_id,))

    async def tasks(self, event_id):
        return await self.db.rows(
            f"SELECT {TASK_FIELDS} FROM tasks AS t WHERE event_id=? AND archived=0 ORDER BY id",
            (event_id,),
        )

    async def task(self, task_id):
        return await self.db.one(
            f"SELECT {TASK_FIELDS},{EVENT_SIDE} AS side,e.project,e.mem_meeting,"
            "e.state AS parent_state,e.title AS event_title,"
            "(SELECT coalesce(max(revision),0) FROM changes WHERE object_type='task' "
            "AND object_id=t.id) AS revision,"
            "p.title AS parent_title,"
            "d.title AS dependency_title FROM tasks AS t "
            "JOIN events AS e ON e.id=t.event_id LEFT JOIN tasks AS p ON p.id=t.parent_id "
            "LEFT JOIN tasks AS d ON d.id=t.depends_on "
            "WHERE t.id=? AND t.archived=0 AND e.archived=0",
            (task_id,),
        )

    async def task_neighbors(self, task):
        return await self.db.rows(
            f"""SELECT t.id,t.title,{EVENT_SIDE} AS side,{TASK_GROUP},
            CASE WHEN t.id=:parent THEN 'Родительская' WHEN t.parent_id=:id THEN 'Подзадача'
            WHEN t.id=:dep THEN 'Блокирует эту' WHEN t.depends_on=:id THEN 'Зависит от этой'
            ELSE 'Относится к' END AS relation FROM tasks t JOIN events e ON e.id=t.event_id
            WHERE t.archived=0 AND e.archived=0 AND (t.id IN (:parent,:dep) OR t.parent_id=:id
            OR t.depends_on=:id OR EXISTS (SELECT 1 FROM related_tasks r WHERE
            (r.first_id=:id AND r.second_id=t.id) OR (r.second_id=:id AND r.first_id=t.id)))
            ORDER BY t.id""",
            {"id": task["id"], "dep": task["depends_on"], "parent": task["parent_id"]},
        )

    async def assigned_tasks(self, user_id=None, *, roles=(), limit=-1):
        return await self.db.rows(
            f"""SELECT t.*,e.title AS event_title,e.state AS parent_state,a.assigned_by,
                {EVENT_SIDE} AS side,
                {TASK_GROUP},e.starts,
                (SELECT group_concat(user_id) FROM task_assignees WHERE task_id=t.id) AS assignees,
                (SELECT json_group_array(group_id) FROM event_groups WHERE event_id=e.id) AS groups
                FROM tasks t JOIN events e ON e.id=t.event_id LEFT JOIN task_assignees a
                ON a.task_id=t.id AND a.user_id=? WHERE t.archived=0 AND e.archived=0 AND
                (? IS NULL OR a.user_id IS NOT NULL OR EXISTS (SELECT 1 FROM json_each(t.role_ids)
                WHERE value IN (SELECT value FROM json_each(?))))
                ORDER BY t.state='done',t.deadline IS NULL,t.deadline,t.id LIMIT ?""",
            (user_id, user_id, json.dumps(list(roles)), limit),
        )

    async def sync_native(
        self,
        native,
        *,
        actor=None,
        notify=True,
        offer_notice=False,
        previous_native=None,
    ):
        """Import/update native event metadata; never resurrect archived planner entries."""
        states = {
            "scheduled": "planning",
            "active": "live",
            "completed": "done",
            "canceled": "canceled",
        }
        async with self.db.transaction() as conn:
            if await fetch_one(
                conn, "SELECT 1 FROM superseded_events WHERE discord_id=?", (native["id"],)
            ):
                return None
            old = await fetch_one(conn, "SELECT * FROM events WHERE discord_id=?", (native["id"],))
            if old and old["state"] in ("canceled", "done"):
                # Terminal native events can still emit a delete after completion.
                return old["id"]
            if not old and await fetch_one(
                conn,
                "SELECT 1 FROM publication_requests WHERE native_id=? OR (native_id IS NULL "
                "AND created>=unixepoch()-180 AND title=? AND starts=?)",
                (native["id"], native["title"], native["starts"]),
            ):
                # Defer this import. Only the ID returned by Discord can bind a planner card.
                return None
            stage = states[native["status"]]
            if (
                old
                and native["status"] == "scheduled"
                and old["state"] in ("draft", "planning", "ready")
            ):
                stage = old["state"]
            values = {
                "title": native["title"][:EVENT_TITLE_LIMIT],
                "description": (native.get("description") or "")[:EVENT_DESCRIPTION_LIMIT],
                "starts": native["starts"],
                "ends": native["ends"],
                "state": stage,
                "open_end": int(native.get("open_end", False)),
            }
            metadata = {
                k: native[k]
                for k in ("native_channel_id", "native_location", "native_cover")
                if k in native
            }
            julian = native.get("created_by_julian", False) or (
                old and old["native_created_by_julian"]
            )
            if old:
                changes = {
                    key: {"was": old[key], "now": value}
                    for key, value in values.items()
                    if old[key] != value
                }
                for key, value in metadata.items():
                    # Existing records have no pre-upgrade baseline for location and cover.
                    known = old["native_snapshot_ready"] or (
                        key == "native_channel_id" and old[key] is not None
                    )
                    before = old[key] if known else (previous_native or {}).get(key, value)
                    if before != value:
                        changes[key] = {"was": before, "now": value}
                revisions = (
                    values
                    | metadata
                    | {
                        "native_created_by_julian": int(bool(julian)),
                        "native_snapshot_ready": int(
                            bool(metadata) or old["native_snapshot_ready"]
                        ),
                    }
                )
                if any(old[key] != value for key, value in revisions.items()):
                    updates = ", ".join(f"{key}=?" for key in revisions)
                    await conn.execute(
                        f"UPDATE events SET {updates} WHERE id=?",
                        (*revisions.values(), old["id"]),
                    )
                if changes:
                    revision = await audit(
                        conn,
                        old["id"],
                        actor,
                        "discord.update" if actor is None else "event.edit",
                        changes,
                    )
                    if notify and not old["archived"]:
                        if stage == "canceled":
                            await notify_event_subscribers(
                                conn,
                                old["id"],
                                native["id"],
                                f"event-cancelled:{native['id']}",
                                "event_cancelled",
                                {"title": values["title"]},
                            )
                        elif stage != "done":
                            details = {
                                k: pair
                                for k, pair in changes.items()
                                if k in ("title", "description", "starts", *metadata)
                            }
                            was_end = None if old["open_end"] else old["ends"]
                            new_end = None if values["open_end"] else values["ends"]
                            if was_end != new_end:
                                details["ends"] = {"was": was_end, "now": new_end}
                            if details and julian and offer_notice:
                                from .event_sync import save_notice

                                await save_notice(conn, old["id"], native["id"], details)
                            elif details:
                                if julian and actor is not None:
                                    await conn.execute(
                                        "UPDATE event_sync_notices SET status='superseded' "
                                        "WHERE event_id=? AND status='pending' AND EXISTS ("
                                        "SELECT 1 FROM json_each(changes) WHERE key IN "
                                        "(SELECT value FROM json_each(?)))",
                                        (old["id"], json.dumps(list(details))),
                                    )
                                await notify_event_subscribers(
                                    conn,
                                    old["id"],
                                    native["id"],
                                    f"event-edited:{revision}",
                                    "event_edited",
                                    {k: pair["now"] for k, pair in details.items()},
                                )
                return old["id"]
            group = await fetch_one(
                conn,
                "SELECT g.id FROM instance i JOIN groups g ON g.id=i.native_group_id "
                "WHERE i.id=1 AND g.archived=0 AND g.side='MEM'",
                (),
            )
            if not group:
                return None
            cur = await conn.execute(
                "INSERT INTO events(id,title,description,starts,ends,state,open_end,discord_id,"
                "native_channel_id,native_location,native_cover,native_snapshot_ready,"
                "native_created_by_julian) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    await allocate_id(conn, "event"),
                    *values.values(),
                    native["id"],
                    native.get("native_channel_id"),
                    native.get("native_location"),
                    native.get("native_cover"),
                    int(bool(metadata)),
                    int(bool(julian)),
                ),
            )
            await conn.execute(
                "INSERT INTO event_groups(event_id,group_id) VALUES(?,?)",
                (cur.lastrowid, group["id"]),
            )
            await audit(conn, cur.lastrowid, None, "discord.import", native)
            return cur.lastrowid
