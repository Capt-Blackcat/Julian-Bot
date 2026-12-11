import pytest_asyncio

from eventops.db import Database
from eventops.domain import Planner


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    await database.open()
    planner = Planner(database)
    await planner.add_group("Ивент", "MEM", actor=42, native_import=True)
    await planner.add_group("Дискорд", "MEM", actor=42)
    await database.write("UPDATE instance SET journal_channel=123 WHERE id=1")
    yield database
    await database.close()


@pytest_asyncio.fixture
async def planner(db):
    return Planner(db)


@pytest_asyncio.fixture
async def eid(planner):
    await planner.add_group("Секретная группа", "MEM", actor=42)
    return await planner.create_event(
        "Закрытый турнир",
        1_800_000_000,
        1_800_010_000,
        "Секретная группа",
        42,
        42,
        description="Описание",
    )
