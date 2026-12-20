"""Предпросмотр и атомарное клонирование событий и деревьев задач."""

import hashlib
import json
from dataclasses import asdict, dataclass

from .domain import (
    UserError,
    allocate_id,
    clean,
    fetch_one,
    read_assignees,
    record_change,
    require_event,
    require_task,
    update_task_assignees,
    validate_dependencies,
    write_assignees,
)

MAX_TASKS = 100
MAX_DAILY = 20


@dataclass(frozen=True)
class ClonePlan:
    kind: str
    source: int
    title: str
    groups: tuple[int, ...] = ()
    destination: int | None = None
    parent: int | None = None
    children: bool = False
    dependencies: bool = False
    dates: bool = False
    people: bool = False
    reminders: bool = False


async def inspect_plan(conn, plan):
    if plan.kind not in ("event", "task"):
        raise UserError("Неизвестный тип копии.")
    root = await require_task(conn, plan.source) if plan.kind == "task" else None
    event = await require_event(
        conn, root["event_id"] if root else plan.source, task_context=bool(root)
    )
    title = clean(plan.title, 160 if root else 120, "Название копии")
    if root:
        dest = await require_event(conn, plan.destination or event["id"], task_context=True)
        if dest["state"] in ("done", "canceled") or dest["side"] != event["side"]:
            raise UserError("Выбери открытое событие той же стороны.")
        if plan.parent:
            parent = await require_task(conn, plan.parent)
            if parent["event_id"] != dest["id"] or parent["state"] == "done":
                raise UserError("Выбери открытую родительскую задачу целевого события.")
        groups = []
    else:
        dest = None
        if not plan.groups or len(plan.groups) > 25 or len(set(plan.groups)) != len(plan.groups):
            raise UserError("Нужно от 1 до 25 разных целевых групп.")
        marks = ",".join("?" for _ in plan.groups)
        groups = [
            dict(g)
            for g in await conn.execute_fetchall(
                f"SELECT id,name,side FROM groups WHERE archived=0 AND id IN ({marks}) ORDER BY id",
                plan.groups,
            )
        ]
        if len(groups) != len(plan.groups) or any(g["side"] != event["side"] for g in groups):
            raise UserError("Нужны действующие группы той же стороны.")
    if not root and plan.children:
        rows = await conn.execute_fetchall(
            "SELECT * FROM tasks WHERE event_id=? AND archived=0 ORDER BY id LIMIT ?",
            (event["id"], MAX_TASKS + 1),
        )
    elif root and plan.children:
        rows = await conn.execute_fetchall(
            "WITH RECURSIVE tree(id) AS (SELECT ? UNION SELECT t.id FROM tasks t JOIN tree "
            "ON t.parent_id=tree.id WHERE t.archived=0 LIMIT ?) SELECT t.* FROM tree "
            "JOIN tasks t ON t.id=tree.id ORDER BY t.id",
            (root["id"], MAX_TASKS + 1),
        )
    else:
        rows = [root] if root else []
    if len(rows) > MAX_TASKS:
        raise UserError(f"За раз можно скопировать до {MAX_TASKS} задач.")
    tasks = [dict(t) for t in rows]
    selected = {t["id"] for t in tasks}
    skipped = sum(1 for t in tasks if t["depends_on"] and t["depends_on"] not in selected)
    people = await read_assignees(conn, "event", event["id"]) if plan.people and not root else []
    for task in tasks:
        task["people"] = await read_assignees(conn, "task", task["id"]) if plan.people else []
    relations = []
    if plan.dependencies and selected:
        for row in await conn.execute_fetchall(
            "SELECT first_id,second_id FROM related_tasks WHERE first_id IN "
            "(SELECT value FROM json_each(?)) OR second_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(selected)),) * 2,
        ):
            if set(row) <= selected:
                relations.append(tuple(row))
            else:
                skipped += 1
    state = {
        "relations": relations,
        "plan": asdict(plan),
        "title": title,
        "event": event,
        "groups": groups,
        "dest": dest["id"] if dest else None,
        "tasks": tasks,
        "people": people,
    }
    signature = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
    return state, signature, skipped


async def preview_clone(db, plan):
    async with db.transaction() as conn:
        state, signature, skipped = await inspect_plan(conn, plan)
    return {
        "fingerprint": signature,
        "tasks": len(state["tasks"]),
        "external": skipped,
        "groups": [g["name"] for g in state["groups"]],
        "destination": state["dest"],
    }


async def apply_clone(db, plan, actor, token, expected):
    async with db.transaction() as conn:
        prior = await fetch_one(conn, "SELECT * FROM clones WHERE token=?", (token,))
        if prior:
            if (prior["actor_id"], prior["kind"], prior["source_id"], prior["fingerprint"]) != (
                actor,
                plan.kind,
                plan.source,
                expected,
            ):
                raise UserError("Открой новый предпросмотр.")
            return prior["result_id"]
        state, signature, _ = await inspect_plan(conn, plan)
        if expected != signature:
            raise UserError("Источник или параметры изменились. Открой новый предпросмотр.")
        used = await fetch_one(
            conn,
            "SELECT count(*) AS n FROM clones WHERE actor_id=? AND created>unixepoch()-86400",
            (actor,),
        )
        if used["n"] >= MAX_DAILY:
            raise UserError(f"Можно подтвердить до {MAX_DAILY} копий за 24 часа.")
        event = state["event"]
        if plan.kind == "event":
            start, end = (event["starts"], event["ends"]) if plan.dates else (None, None)
            owner = next(iter(state["people"]), None)
            cursor = await conn.execute(
                "INSERT INTO events(id,title,description,starts,ends,open_end,deadline,state,"
                "owner_id,creator_id)"
                " VALUES(?,?,?,?,?,?,?,'draft',?,?)",
                (
                    await allocate_id(conn, "event"),
                    state["title"],
                    event["description"],
                    start,
                    end,
                    event["open_end"] if plan.dates else 1,
                    event["deadline"] if plan.dates else None,
                    owner,
                    actor,
                ),
            )
            target = cursor.lastrowid
            await conn.executemany(
                "INSERT INTO event_groups(event_id,group_id) VALUES(?,?)",
                [(target, group["id"]) for group in state["groups"]],
            )
            await conn.execute(
                "UPDATE events SET project=?,mem_meeting=?,role_ids=?,lead_id=? WHERE id=?",
                (
                    event["project"],
                    event["mem_meeting"],
                    event["role_ids"] if plan.people else "[]",
                    (event["lead_id"] or event["creator_id"])
                    if plan.people
                    and (event["side"] == "ADM" or event["mem_meeting"])
                    and not event["project"]
                    else None,
                    target,
                ),
            )
            await write_assignees(conn, "event", target, state["people"])
        else:
            target = state["dest"]
        mapping = {}
        allowed_groups = {g["id"] for g in state["groups"]}
        if not allowed_groups:
            allowed_groups = {
                r[0]
                for r in await conn.execute_fetchall(
                    "SELECT group_id FROM event_groups WHERE event_id=?", (target,)
                )
            }
        for task in state["tasks"]:
            mode = task["reminder_mode"] if plan.reminders else "off"
            if mode == "group" and task["reminder_group"] not in allowed_groups:
                mode = "off"
            cursor = await conn.execute(
                "INSERT INTO tasks(id,event_id,title,description,creator_id,owner_id,deadline,"
                "reminders_enabled,reminder_mode,reminder_group,reminder_config)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    await allocate_id(conn, "task"),
                    target,
                    state["title"]
                    if plan.kind == "task" and task["id"] == plan.source
                    else task["title"],
                    task["description"],
                    actor,
                    next(iter(task["people"]), None),
                    task["deadline"] if plan.dates else None,
                    int(mode != "off"),
                    mode,
                    task["reminder_group"] if mode == "group" else None,
                    task["reminder_config"] if mode == "custom" else None,
                ),
            )
            mapping[task["id"]] = cursor.lastrowid
            if plan.people:
                await conn.execute(
                    "UPDATE tasks SET role_ids=? WHERE id=?", (task["role_ids"], cursor.lastrowid)
                )
            await update_task_assignees(conn, cursor.lastrowid, [], task["people"], actor)
        for task in state["tasks"]:
            old_id = task["id"]
            parent = (
                plan.parent
                if plan.kind == "task" and old_id == plan.source
                else mapping.get(task["parent_id"])
            )
            depends = mapping.get(task["depends_on"]) if plan.dependencies else None
            await conn.execute(
                "UPDATE tasks SET parent_id=?,depends_on=? WHERE id=?",
                (parent, depends, mapping[old_id]),
            )
        await conn.executemany(
            "INSERT INTO related_tasks VALUES(?,?)",
            [sorted((mapping[a], mapping[b])) for a, b in state["relations"]],
        )
        await validate_dependencies(conn, target)
        result = target if plan.kind == "event" else mapping[plan.source]
        if plan.kind == "task":
            await conn.execute(
                "UPDATE events SET state='planning' WHERE id=? AND state='ready'", (target,)
            )
        await record_change(
            conn,
            actor,
            "clone",
            plan.kind + ".clone",
            plan.kind,
            result,
            {"source": plan.source, "task_count": len(mapping), "options": asdict(plan)},
        )
        await conn.execute(
            "INSERT INTO clones(token,actor_id,kind,source_id,result_id,fingerprint) "
            "VALUES(?,?,?,?,?,?)",
            (token, actor, plan.kind, plan.source, result, signature),
        )
        return result
