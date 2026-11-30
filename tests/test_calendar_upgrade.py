import sqlite3
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from eventops.commands import AssignedView, EventsView
from eventops.db import SCHEMA, Database
from eventops.domain import Planner
from eventops.ui import MonthView, TaskSettings, local_date


async def test_upgrade_and_organizer_views(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as legacy:
        legacy.executescript(SCHEMA + "PRAGMA user_version=1;")
        legacy.execute("INSERT INTO events(title,starts,ends) VALUES('Старая запись',100,101)")
        legacy.execute("INSERT INTO tasks(event_id,title,owner_id) VALUES(1,'Старая задача',42)")
    db = Database(path)
    await db.open()
    try:
        assert (await db.one("SELECT deadline FROM tasks WHERE id=1"))["deadline"] is None
        planner = Planner(db)
        tz = ZoneInfo("Europe/Moscow")
        now = datetime.now(tz)
        day = local_date("19.11", tz)
        assert (day.day, day.month, day.year) == (19, 11, now.year)
        start = int(now.replace(day=1, hour=19, minute=0).timestamp())
        eid = await planner.create_event("Zomboid", start, start + 1, "Игры", 42, 42, open_end=True)
        tid = await planner.add_task(eid, "Проверить сервер", 42, None, None, 42)
        await planner.change_task(tid, 42, deadline=start, owner=43)
        bot = SimpleNamespace(db=db, planner=planner, config=SimpleNamespace(timezone=tz))
        month = await MonthView(bot, 42).render()
        assert "1*" in month.description and str(now.year) not in month.description
        search = await EventsView(bot, 42, "ZOM").render()
        assert "Zomboid" in search.description and "Старая запись" not in search.description
        assigned = await AssignedView(bot, 42, 43).render()
        assert assigned.fields[0].name.endswith("Проверить сервер")
        assert "19:00" in assigned.fields[0].value
        settings = await TaskSettings(bot, 42, tid).render()
        assert "<@43>" in settings.description
        assert len(await db.rows("SELECT * FROM tasks")) == 2
    finally:
        await db.close()
