import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from eventops.commands import AssignedView
from eventops.db import Database
from eventops.domain import Planner, task_code
from eventops.migrations import MIGRATIONS
from eventops.ui import EventsView, matching_events
from eventops.workspace import ListFilter


async def choices(view):
    await view.render()
    return {
        int(option.value) for child in view.children for option in getattr(child, "options", ())
    }


async def test_my_incoming_and_outgoing(db, planner, eid):
    from eventops.workspace import MyWorkspace

    bot = SimpleNamespace(db=db, planner=planner, config=SimpleNamespace(guild_id=1))
    view = MyWorkspace(bot, 42, admin=True)
    await planner.add_task(eid, "Входящая", 42, None, None, 43)
    await planner.add_task(eid, "Самоназначение", 42, None, None, 42)
    await planner.add_task(eid, "Исходящая", 43, None, None, 42)
    text = str((await view.render()).to_dict())
    assert "Входящая" in text and "Самоназначение" in text and "Исходящая" not in text
    await planner.add_task(eid, "Ролевая", None, None, None, 43, roles=[51])
    own = await planner.add_task(eid, "Моя роль", None, None, None, 42, roles=[51])
    await planner.change_task(own, 43, roles=[51, 52])
    rows = await view.records("task", [51])
    assert {r["title"] for r in rows if r["assigned"]} == {
        "Входящая",
        "Ролевая",
        "Самоназначение",
        "Моя роль",
    }
    assert {r["title"] for r in rows if r["delegated"]} == {
        "Самоназначение",
        "Исходящая",
        "Моя роль",
    }
    assert any(r["id"] == own and r["assigned"] for r in await view.records("task", [52]))


async def test_catalog_filters_and_task_codes(db, planner, eid):
    group = await planner.add_group("Разработка", "ADM", actor=42)
    config = SimpleNamespace(timezone=ZoneInfo("UTC"), guild_id=1)
    member = SimpleNamespace(id=44, roles=[SimpleNamespace(id=51)], bot=False)
    guild = SimpleNamespace(fetch_member=AsyncMock(return_value=member))
    bot = SimpleNamespace(db=db, planner=planner, config=config, get_guild=lambda _: guild)
    ids = {}
    for kind in ("мит", "проект", "завершённый мит", "завершённое событие"):
        group_name = "Ивент" if kind.endswith("событие") else group["name"]
        ids[kind] = await planner.create_event(
            kind, 100, 200, group_name, 42, 42, description=kind, project=kind == "проект"
        )
        if kind.startswith("заверш"):
            await db.write("UPDATE events SET state='done' WHERE id=?", (ids[kind],))

    direct = await planner.add_task(ids["мит"], "Протокол", 43, None, None, 42)
    role = await planner.add_task(ids["проект"], "Программа", None, None, None, 42, roles=[51])
    free = await planner.add_task(eid, "Итоги", None, None, None, 42)
    await planner.change_task(free, 42, state="completed")
    view = AssignedView(bot, 42)
    assert await choices(view) == {direct, role}
    view.show_closed = True
    assert await choices(view) == {direct, role, free}
    view.show_closed = False
    assert task_code(await planner.task(role)) == f"ADM-{group['id']}РАЗ-{role}"
    form = ListFilter(view, groups=await planner.groups())
    assert f"#{group['id']} · Разработка" in {opt.label for opt in form.group.options}
    view.group_filter = group["id"]
    assert await choices(view) == {direct, role}
    view.assignee_filter, view.assignee_role = 51, True
    assert await choices(view) == {role}
    view.assignee_filter, view.assignee_role = 44, False
    assert await choices(view) == {role}
    member.roles.clear()
    assert await choices(view) == set()
    view.assignee_filter = view.group_filter = None
    view.state_filter = "done"
    assert await choices(view) == {free}

    for kind, active, finished in (
        ("meet", ids["мит"], ids["завершённый мит"]),
        ("event", eid, ids["завершённое событие"]),
    ):
        view = EventsView(bot, 42, "", kind=kind)
        assert await choices(view) == {active}
        assert {r["id"] for r in await matching_events(bot, "", kind=kind)} == {active}
        view.state_filter = "done"
        assert await choices(view) == {finished}
    assert await choices(EventsView(bot, 42, "", kind="project")) == {ids["проект"]}
    assert {r["id"] for r in await planner.list_events(0, 300, private=True, completed=True)} == {
        ids["завершённый мит"],
        ids["завершённое событие"],
    }


async def test_closed_project_and_canceled_tasks(db, planner):
    from eventops.ui import TaskView

    await planner.add_group("Команда", "ADM", actor=42)
    bot = SimpleNamespace(db=db, planner=planner, config=SimpleNamespace(timezone=ZoneInfo("UTC")))
    pid = await planner.create_event(
        "План", None, None, "Команда", 42, 42, project=True, description="Этапы"
    )
    ids = [await planner.add_task(pid, f"Пункт {n}", 43, None, None, 42) for n in range(10)]
    await planner.change_task(ids[0], 42, state="completed")
    await planner.change_task(ids[1], 42, state="canceled")
    card = TaskView(bot, 42, pid)
    assert "1/10" in (await card.render()).description
    assert {r["id"] for r in card.rows} == set(ids[2:])
    card.show_closed = True
    await card.render()
    assert len(card.rows) == 10
    for status in ("done", "canceled"):
        await db.write("UPDATE events SET state=? WHERE id=?", (status, pid))
        assert not await matching_events(bot, "План", kind="project")
        view = EventsView(bot, 42, "", kind="project")
        assert not await choices(view)
        view.show_closed = True
        assert await choices(view) == {pid}
        view.state_filter = status
        assert await choices(view) == {pid}


async def test_upgrade_425_converts_only_existing_meetings(tmp_path, monkeypatch):
    db = Database(tmp_path / "existing.sqlite3")
    planner = Planner(db)
    with monkeypatch.context() as patch:
        for version in list(MIGRATIONS):
            if version >= 40206:
                patch.delitem(MIGRATIONS, version)
        await db.open()
        try:
            for name, side in (("Штаб", "ADM"), ("Общие", "MEM")):
                await planner.add_group(name, side, actor=42)
            ids = []
            for name, group, project_flag in (
                ("Сбор", "Штаб", False),
                ("План", "Штаб", True),
                ("Игра", "Общие", False),
            ):
                pk = await db.write(
                    "INSERT INTO events(title,open_end,creator_id,project) VALUES(?,1,42,?)",
                    (name, project_flag),
                )
                await db.write(
                    "INSERT INTO event_groups SELECT ?,id FROM groups WHERE name=?", (pk, group)
                )
                ids.append(pk)
            old, project, public = ids
            task = await db.write("INSERT INTO tasks(event_id,title) VALUES(?,'Список')", (old,))
            await db.write("INSERT INTO task_assignees VALUES(?,43,42)", (task,))
            await db.write("INSERT INTO meeting_sessions VALUES(?,?,?,?)", (old, 42, 110, 1))
            for source, kind, key in (
                ("meeting", "invite", old),
                ("adm_notice", "event", old),
                ("adm_notice", "task", task),
            ):
                payload = json.dumps(dict(source=source, kind=kind, id=key))
                await db.write(
                    "INSERT INTO deliveries(operation,actor_id,kind,target,data) "
                    "VALUES(?,42,'dm',43,?)",
                    (kind, payload),
                )
        finally:
            await db.close()
    await db.open()
    try:
        assert (await db.one("PRAGMA user_version"))["user_version"] == max(MIGRATIONS)
        assert (
            (await planner.event(old))["project"] == (await planner.event(project))["project"] == 1
        )
        assert not (await planner.event(public))["project"]
        assert [r["id"] for r in await planner.assigned_tasks(43)] == [task]
        assert not await db.rows("SELECT * FROM meeting_sessions")
        assert {r["operation"]: r["status"] for r in await db.rows("SELECT * FROM deliveries")} == {
            "invite": "skipped",
            "event": "skipped",
            "task": "queued",
        }
        new = await planner.create_event("Пятница", None, None, "Штаб", 42, 42, description="Сбор")
    finally:
        await db.close()
    await db.open()
    try:
        assert not (await planner.event(new))["project"]
        assert not await db.rows("PRAGMA foreign_key_check")
    finally:
        await db.close()
