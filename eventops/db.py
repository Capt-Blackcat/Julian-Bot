import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

SCHEMA = """
PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY,
 title TEXT NOT NULL,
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
CREATE TABLE IF NOT EXISTS tasks (
 id INTEGER PRIMARY KEY,
 event_id INTEGER NOT NULL REFERENCES events(id),
 parent_id INTEGER REFERENCES tasks(id),
 title TEXT NOT NULL,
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
 actor_id INTEGER,
 action TEXT NOT NULL,
 detail TEXT NOT NULL,
 created INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS audit_event ON audit(event_id, id);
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
        version = (await self.conn.execute_fetchall("PRAGMA user_version"))[0][0]
        if version not in (0, 1, 2, 3):
            raise RuntimeError(f"Неизвестная версия базы: {version}")
        await self.conn.executescript(SCHEMA)
        async with self.transaction() as conn:
            columns = await conn.execute_fetchall("PRAGMA table_info(tasks)")
            if not any(column[1] == "deadline" for column in columns):
                await conn.execute("ALTER TABLE tasks ADD COLUMN deadline INTEGER")
            if version < 3:
                await conn.execute(
                    "INSERT OR IGNORE INTO task_assignees(task_id,user_id) "
                    "SELECT id,owner_id FROM tasks WHERE owner_id IS NOT NULL"
                )
                await conn.execute(
                    "INSERT OR IGNORE INTO event_assignees(event_id,user_id) "
                    "SELECT id,owner_id FROM events WHERE owner_id IS NOT NULL"
                )
                await conn.execute("PRAGMA user_version=3")

    async def close(self):
        if self.conn:
            await self.conn.close()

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
