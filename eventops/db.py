import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

PUBLISH_DEFAULTS_TABLE = """
CREATE TABLE IF NOT EXISTS event_publish_defaults (
 id INTEGER PRIMARY KEY CHECK(id=1),
 voice_channel_id INTEGER,
 location TEXT,
 duration_minutes INTEGER CHECK(duration_minutes > 0),
 CHECK(voice_channel_id IS NULL OR location IS NULL)
)
"""

SCHEMA = f"""
PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY,
 title TEXT NOT NULL,
 description TEXT NOT NULL DEFAULT '',
 group_name TEXT NOT NULL DEFAULT 'Общее',
 starts INTEGER NOT NULL,
 ends INTEGER NOT NULL CHECK(ends > starts),
 state TEXT NOT NULL DEFAULT 'planning'
   CHECK(state IN ('draft','planning','ready','live','done','canceled')),
 owner_id INTEGER,
 discord_id INTEGER UNIQUE,
 open_end INTEGER NOT NULL DEFAULT 0,
 archived INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS events_dates ON events(archived, starts, ends);
CREATE TABLE IF NOT EXISTS superseded_events (
 discord_id INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS tasks (
 id INTEGER PRIMARY KEY,
 event_id INTEGER NOT NULL REFERENCES events(id),
 parent_id INTEGER REFERENCES tasks(id),
 title TEXT NOT NULL,
 description TEXT NOT NULL DEFAULT '',
 deadline INTEGER,
 owner_id INTEGER,
 state TEXT NOT NULL DEFAULT 'todo' CHECK(state IN ('todo','doing','blocked','done')),
 problem TEXT NOT NULL DEFAULT '',
 depends_on INTEGER REFERENCES tasks(id),
 archived INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tasks_event ON tasks(event_id, archived);
CREATE TABLE IF NOT EXISTS event_assignees (
 event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
 user_id INTEGER NOT NULL,
 PRIMARY KEY(event_id, user_id)
);
CREATE TABLE IF NOT EXISTS task_assignees (
 task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
 user_id INTEGER NOT NULL,
 PRIMARY KEY(task_id, user_id)
);
CREATE INDEX IF NOT EXISTS task_assignees_by_user ON task_assignees(user_id, task_id);
CREATE TABLE IF NOT EXISTS audit (
 id INTEGER PRIMARY KEY,
 event_id INTEGER NOT NULL,
 task_id INTEGER REFERENCES tasks(id),
 actor_id INTEGER,
 action TEXT NOT NULL,
 detail TEXT NOT NULL,
 created INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS audit_event ON audit(event_id, id);
CREATE INDEX IF NOT EXISTS audit_task ON audit(task_id, action, id);
CREATE TABLE IF NOT EXISTS interests (
 event_id INTEGER NOT NULL,
 user_id INTEGER NOT NULL,
 PRIMARY KEY(event_id, user_id)
);
CREATE TABLE IF NOT EXISTS role_events (
 id INTEGER PRIMARY KEY,
 status TEXT NOT NULL,
 ends INTEGER
);
CREATE TABLE IF NOT EXISTS panels (
 message_id INTEGER PRIMARY KEY,
 channel_id INTEGER NOT NULL,
 starts INTEGER,
 ends INTEGER
);
{PUBLISH_DEFAULTS_TABLE};
PRAGMA user_version=5;
COMMIT;
"""


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.lock = asyncio.Lock()
        self.conn = None

    async def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        try:
            version = (await self.conn.execute_fetchall("PRAGMA user_version"))[0][0]
            if version not in (0, 4, 5):
                raise RuntimeError(
                    f"Для чистого запуска укажи новый DATABASE_PATH в .env. "
                    f"Существующая база: {self.path} (версия {version})."
                )
            if version == 0:
                tables = await self.conn.execute_fetchall(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' LIMIT 1"
                )
                if tables:
                    raise RuntimeError(f"Укажи новый DATABASE_PATH в .env: {self.path}.")
            if version == 4:
                async with self.transaction() as conn:
                    if (await conn.execute_fetchall("PRAGMA user_version"))[0][0] == 4:
                        await conn.execute(
                            "ALTER TABLE events ADD COLUMN description TEXT NOT NULL DEFAULT ''"
                        )
                        await conn.execute(PUBLISH_DEFAULTS_TABLE)
                        await conn.execute("PRAGMA user_version=5")
            await self.conn.executescript(SCHEMA)
        except BaseException:
            await self.close()
            raise

    async def close(self):
        if self.conn:
            await self.conn.close()
            self.conn = None

    @asynccontextmanager
    async def transaction(self):
        async with self.lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def rows(self, sql, args=()):
        async with self.lock:
            return [dict(row) for row in await self.conn.execute_fetchall(sql, args)]

    async def one(self, sql, args=()):
        rows = await self.rows(sql, args)
        return rows[0] if rows else None

    async def write(self, sql, args=()):
        async with self.transaction() as conn:
            cursor = await conn.execute(sql, args)
            return cursor.lastrowid
