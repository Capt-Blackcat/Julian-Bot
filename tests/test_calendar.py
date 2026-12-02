import sqlite3
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from eventops.commands import AssignedView
from eventops.db import Database
from eventops.ui import EventsView, MonthView, local_date


async def test_fresh_database_does_not_open_legacy_schema(tmp_path):
    old_path = tmp_path / "old.db"
    with closing(sqlite3.connect(old_path)) as legacy, legacy:
        legacy.executescript(
            "CREATE TABLE events (id INTEGER); INSERT INTO events VALUES (1); "
            "PRAGMA user_version=3;"
        )
    existing = old_path.read_bytes()
    old = Database(old_path)
    with pytest.raises(RuntimeError, match="DATABASE_PATH"):
        await old.open()
    assert old.conn is None and old_path.read_bytes() == existing

    fresh = Database(tmp_path / "fresh.db")
    await fresh.open()
    try:
        assert not await fresh.rows("SELECT * FROM events")
        assert not await fresh.rows("SELECT * FROM tasks")
        assert not await fresh.rows("SELECT * FROM audit")
    finally:
        await fresh.close()


@pytest.mark.parametrize("version", [0, 4, 5, 6, 7, 8, 9, 10, 30101])
async def test_existing_unrelated_or_legacy_file_is_preserved(tmp_path, version):
    path = tmp_path / "existing.db"
    with closing(sqlite3.connect(path)) as old, old:
        old.executescript(
            f"CREATE TABLE sample(id); INSERT INTO sample VALUES(42); "
            f"PRAGMA user_version={version};"
        )
    original = path.read_bytes()
    with pytest.raises(RuntimeError, match="DATABASE_PATH"):
        await Database(path).open()
    assert path.read_bytes() == original


async def test_database_survives_restart_and_rejects_another_guild(tmp_path):
    path = tmp_path / "julian.db"
    db = Database(path, guild_id=20)
    await db.open()
    await db.write(
        "INSERT INTO characters(user_id,name,name_key,emoji,story) VALUES(1,'A','a','','')"
    )
    await db.close()
    with pytest.raises(RuntimeError, match="другому серверу"):
        await Database(path, guild_id=21).open()
    await db.open()
    try:
        assert (await db.one("SELECT name FROM characters"))["name"] == "A"
        assert not await db.rows("PRAGMA foreign_key_check")
        assert not await db.rows("SELECT * FROM groups")
    finally:
        await db.close()


async def test_month_search_and_assignments(db, planner):
    tz = ZoneInfo("Europe/Moscow")
    now = datetime.now(tz)
    day = local_date("19.11", tz)
    assert (day.day, day.month, day.year) == (19, 11, now.year)
    start = int(now.replace(day=1, hour=19, minute=0).timestamp())
    eid = await planner.create_event(
        "Zomboid", start, start + 1, "Ивент", 42, 42, open_end=True, description="Описание"
    )
    tid = await planner.add_task(eid, "Проверить сервер", [44, 43], None, None, 42, deadline=start)
    bot = SimpleNamespace(db=db, planner=planner, config=SimpleNamespace(timezone=tz))
    month = await MonthView(bot, 42).render()
    assert "1*" in month.description and str(now.year) not in month.description
    search = await EventsView(bot, 42, "ZOM").render()
    assert "Zomboid" in search.description
    assigned = await AssignedView(bot, 42, 43).render()
    assert assigned.fields[0].name.endswith("Проверить сервер")
    assert "19:00" in assigned.fields[0].value
    assert [task["id"] for task in await planner.assigned_tasks(44)] == [tid]
    await planner.change_task(tid, 42, owner=[])
    assert not await planner.assigned_tasks(44)
