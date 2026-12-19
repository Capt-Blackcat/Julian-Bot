"""Move a task tree atomically. Negative event keys are reserved for loose ADM tasks."""

import json

from .domain import (
    UserError,
    fetch_one,
    record_change,
    require_event,
    require_task,
    validate_dependencies,
)


async def location(conn, eid):
    if eid < 0:
        group = await fetch_one(
            conn, "SELECT name FROM groups WHERE id=? AND side='ADM' AND archived=0", (-eid,)
        )
        if not group:
            raise UserError("Группа ADM недоступна.")
        return {
            "id": eid,
            "name": "Без проекта · " + group["name"],
            "groups": [-eid],
            "state": "planning",
        }
    event = await require_event(conn, eid)
    if event["side"] != "ADM" or event["state"] in ("done", "canceled"):
        raise UserError("Выбери открытую карточку ADM.")
    groups = await conn.execute_fetchall(
        "SELECT g.id FROM event_groups m JOIN groups g ON g.id=m.group_id "
        "WHERE m.event_id=? AND g.archived=0 AND g.side='ADM' ORDER BY g.id",
        (eid,),
    )
    return {
        "id": eid,
        "name": f"#{eid} · {event['title']}",
        "groups": [g[0] for g in groups],
        "state": event["state"],
        "project": event["project"],
    }


async def tree(conn, tid):
    rows = await conn.execute_fetchall(
        """
        WITH RECURSIVE tree(id) AS (SELECT ? UNION SELECT t.id FROM tasks t
        JOIN tree ON t.parent_id=tree.id)
        SELECT t.id,t.event_id,t.parent_id,t.state,t.archived,t.depends_on,t.reminder_group,
        t.reminder_mode,(SELECT max(revision) FROM changes WHERE object_type='task'
        AND object_id=t.id) AS revision FROM tasks t JOIN tree ON tree.id=t.id ORDER BY t.id
    """,
        (tid,),
    )
    return [dict(r) for r in rows]


async def inspect_move(conn, tid, destination):
    root = await require_task(conn, tid)
    source = await location(conn, root["event_id"])
    target = await location(conn, destination)
    if not target.get("project", True):
        raise UserError("Выбери проект или группу без проекта.")
    if source["id"] == destination:
        raise UserError("Задача уже здесь.")
    rows = await tree(conn, tid)
    if any(t["event_id"] != source["id"] for t in rows):
        raise UserError("Сначала проверь привязки подзадач.")
    await check_links(conn, rows)
    return {
        "task": tid,
        "name": root["title"],
        "source": source,
        "target": target,
        "parent": root["parent_id"],
        "rows": rows,
    }


async def check_links(conn, rows):
    ids = json.dumps([r["id"] for r in rows])
    invalid = await fetch_one(
        conn,
        """
        WITH moved AS (SELECT value AS id FROM json_each(?)),
        edges(a,b) AS (SELECT id,depends_on FROM tasks WHERE archived=0 AND depends_on IS NOT NULL
            UNION ALL SELECT first_id,second_id FROM related_tasks),
        linked(id) AS (SELECT a FROM edges WHERE b IN moved
                       UNION SELECT b FROM edges WHERE a IN moved)
        SELECT linked.id FROM linked LEFT JOIN tasks t ON t.id=linked.id
        LEFT JOIN events e ON e.id=t.event_id
        WHERE linked.id NOT IN moved AND (t.id IS NULL OR t.archived OR e.archived OR NOT EXISTS
        (SELECT 1 FROM event_groups m JOIN groups g ON g.id=m.group_id
         WHERE m.event_id=e.id AND g.side='ADM' AND g.archived=0)) LIMIT 1
        """,
        (ids,),
    )
    if invalid:
        raise UserError(f"Проверь связь с недоступной задачей #{invalid['id']}.")
    await validate_dependencies(conn, rows[0]["event_id"])


async def relocate(conn, plan, actor, *, undo=False):
    target = plan["source" if undo else "target"]
    eid = target["id"]
    if eid < 0:
        await conn.execute(
            "INSERT OR IGNORE INTO events(id,title,open_end,project) VALUES(?,'Без проекта',1,1)",
            (eid,),
        )
        await conn.execute("INSERT OR IGNORE INTO event_groups VALUES(?,?)", (eid, -eid))
    for t in plan["rows"]:
        group = t["reminder_group"]
        if not undo and t["reminder_mode"] == "group" and group not in target["groups"]:
            group = target["groups"][0]
        await conn.execute(
            "UPDATE tasks SET event_id=?,reminder_group=? WHERE id=?", (eid, group, t["id"])
        )
    await conn.execute(
        "UPDATE tasks SET parent_id=? WHERE id=?", (plan["parent"] if undo else None, plan["task"])
    )
    await conn.execute(
        "UPDATE audit SET event_id=? WHERE task_id IN (SELECT value FROM json_each(?))",
        (eid, json.dumps([t["id"] for t in plan["rows"]])),
    )
    await validate_dependencies(conn, eid)
    if target["state"] == "ready" and any(
        t["state"] != "done" and not t["archived"] for t in plan["rows"]
    ):
        await conn.execute("UPDATE events SET state='planning' WHERE id=?", (eid,))
        await record_change(
            conn, actor, "status", "event.reopen", "event", eid, {"reason": "Перенос задачи"}
        )


async def move_task(db, plan, actor):
    async with db.transaction() as conn:
        tid = plan["task"]
        if await inspect_move(conn, tid, plan["target"]["id"]) != plan:
            raise UserError("Задача или назначение изменились. Повтори перенос.")
        await relocate(conn, plan, actor)
        detail = dict(plan, title=f"{plan['source']['name'][:72]} → {plan['target']['name'][:72]}")
        await record_change(conn, actor, "edit", "task.move", "task", tid, detail)


async def undo_move(conn, plan, actor):
    tid = plan["task"]
    current = await tree(conn, tid)
    for key in ("source", "target"):
        info = plan[key]
        fresh = await location(conn, info["id"])
        if fresh["groups"] != info["groups"]:
            raise UserError("Состав групп изменился.")
        plan[key] = fresh
    if [t["id"] for t in current] != [t["id"] for t in plan["rows"]]:
        raise UserError("Состав подзадач изменился.")
    for t, old in zip(current, plan["rows"], strict=True):
        if (
            t["event_id"] != plan["target"]["id"]
            or t["archived"] != old["archived"]
            or (t["id"] != tid and t["revision"] != old["revision"])
        ):
            raise UserError("Подзадачи изменились после переноса.")
    if plan["parent"]:
        parent = await require_task(conn, plan["parent"])
        if parent["event_id"] != plan["source"]["id"] or parent["state"] == "done":
            raise UserError("Прежняя родительская задача закрыта или перемещена.")
    await check_links(conn, current)
    await relocate(conn, plan, actor, undo=True)
