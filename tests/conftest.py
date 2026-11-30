import pytest_asyncio

from eventops.db import Database
from eventops.domain import Planner


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    await database.open()
    yield database
    await database.close()


@pytest_asyncio.fixture
async def planner(db):
    return Planner(db)


@pytest_asyncio.fixture
async def eid(planner):
    return await planner.create_event(
        "Закрытый турнир", 1_800_000_000, 1_800_010_000, "Секретная группа", 42, 42
    )
