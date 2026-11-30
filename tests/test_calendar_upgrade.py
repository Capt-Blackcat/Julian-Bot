import json
import sqlite3
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from eventops.commands import AssignedView
from eventops.db import SCHEMA, Database
from eventops.domain import Planner, assignee_ids
from eventops.ui import AuditView, EventsView, MonthView, TaskSettings, local_date


@pytest.mark.parametrize("version", [1, 2])
async def test_upgrade_and_organizer_views(tmp_path, version):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as legacy, legacy:
        legacy.executescript(SCHEMA)
        legacy.executescript("DROP TABLE task_assignees; DROP TABLE event_assignees;")
        legacy.execute(f"PRAGMA user_version={version}")
        if version == 2:
            legacy.execute("ALTER TABLE tasks ADD COLUMN deadline INTEGER")
        legacy.execute(
            "INSERT INTO events(title,starts,ends,owner_id) VALUES('Старая запись',100,101,42)"
        )
        legacy.execute("INSERT INTO tasks(event_id,title,owner_id) VALUES(1,'Старая задача',42)")
        legacy.execute(
            "INSERT INTO audit(event_id,actor_id,action,detail) VALUES(1,42,'task.edit',?)",
            (json.dumps({"task": 1, "problem": {"was": "", "now": "Старый стоп"}}),),
        )
    db = Database(path)
    await db.open()
    try:
        assert (await db.one("SELECT deadline FROM tasks WHERE id=1"))["deadline"] is None
        planner = Planner(db)
        assert assignee_ids(await planner.event(1)) == [42]
        assert assignee_ids(await planner.task(1)) == [42]
        assert [task["id"] for task in await planner.assigned_tasks(42)] == [1]
        tz = ZoneInfo("Europe/Moscow")
        now = datetime.now(tz)
        day = local_date("19.11", tz)
        assert (day.day, day.month, day.year) == (19, 11, now.year)
        start = int(now.replace(day=1, hour=19, minute=0).timestamp())
        eid = await planner.create_event("Zomboid", start, start + 1, "Игры", 42, 42, open_end=True)
        tid = await planner.add_task(eid, "Проверить сервер", 42, None, None, 42)
        await planner.change_task(tid, 42, deadline=start, owner=[44, 43, 43])
        bot = SimpleNamespace(db=db, planner=planner, config=SimpleNamespace(timezone=tz))
        month = await MonthView(bot, 42).render()
        assert "1*" in month.description and str(now.year) not in month.description
        search = await EventsView(bot, 42, "ZOM").render()
        assert "Zomboid" in search.description and "Старая запись" not in search.description
        assigned = await AssignedView(bot, 42, 43).render()
        assert assigned.fields[0].name.endswith("Проверить сервер")
        assert "19:00" in assigned.fields[0].value
        assert [task["id"] for task in await planner.assigned_tasks(44)] == [tid]
        settings = await TaskSettings(bot, 42, tid).render()
        assert "<@43> <@44>" in settings.description
        audit = AuditView(bot, 42, 1)
        audit.filter = "problems"
        assert "Старый стоп" in (await audit.render()).description
        await planner.change_task(tid, 42, owner=[])
        assert not await planner.assigned_tasks(44)
        assert assignee_ids(await planner.task(tid)) == []
        assert len(await db.rows("SELECT * FROM tasks")) == 2
    finally:
        await db.close()
