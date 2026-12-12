import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from .community_db import PROFILE_SCHEMA, TASK_DM_SCHEMA
from .migrations import MIGRATIONS, migrate

GROUP_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS groups (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        name_key TEXT NOT NULL,
        side TEXT NOT NULL CHECK(side IN ('ADM','MEM')),
        archived INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS event_groups (
        event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        group_id INTEGER NOT NULL REFERENCES groups(id),
        PRIMARY KEY(event_id, group_id)
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS group_names_active ON groups(name_key) WHERE archived=0",
    "CREATE INDEX IF NOT EXISTS event_groups_by_group ON event_groups(group_id, event_id)",
)
FOUNDATION_VERSION = 30101
APPLICATION_ID = 0x4A554C33  # JUL3

EVENT_COLUMNS = """
 id INTEGER PRIMARY KEY,
 title TEXT NOT NULL,
 description TEXT NOT NULL DEFAULT '',
 starts INTEGER,
 ends INTEGER,
 deadline INTEGER,
 state TEXT NOT NULL DEFAULT 'planning'
   CHECK(state IN ('draft','planning','ready','live','done','canceled')),
 owner_id INTEGER,
 discord_id INTEGER UNIQUE,
 open_end INTEGER NOT NULL DEFAULT 0,
 archived INTEGER NOT NULL DEFAULT 0,
 CHECK((starts IS NULL AND ends IS NULL AND open_end=1)
    OR (starts IS NOT NULL AND ends IS NOT NULL AND ends > starts))
"""

SCHEMA = f"""
PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS events (
 {EVENT_COLUMNS}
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
 creator_id INTEGER,
 reminders_enabled INTEGER NOT NULL DEFAULT 1,
 state TEXT NOT NULL DEFAULT 'todo' CHECK(state IN ('todo','doing','blocked','done')),
 problem TEXT NOT NULL DEFAULT '',
 depends_on INTEGER REFERENCES tasks(id),
 archived INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tasks_event ON tasks(event_id, archived);
CREATE INDEX IF NOT EXISTS task_deadlines ON tasks(deadline)
 WHERE archived=0 AND reminders_enabled=1;
CREATE INDEX IF NOT EXISTS event_deadlines ON events(deadline) WHERE archived=0;
CREATE TABLE IF NOT EXISTS event_assignees (
 event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
 user_id INTEGER NOT NULL,
 PRIMARY KEY(event_id, user_id)
);
CREATE TABLE IF NOT EXISTS task_assignees (
 task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
 user_id INTEGER NOT NULL,
 assigned_by INTEGER,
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
{";".join(GROUP_SCHEMA)};
CREATE TABLE IF NOT EXISTS announcement_defaults (
 id INTEGER PRIMARY KEY CHECK(id=1),
 channel_id INTEGER NOT NULL,
 role_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS event_announcements (
 native_id INTEGER PRIMARY KEY,
 event_id INTEGER NOT NULL REFERENCES events(id),
 channel_id INTEGER NOT NULL,
 role_id INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending',
 next_attempt INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS reminder_settings (
 kind TEXT PRIMARY KEY,
 channel_id INTEGER,
 offsets TEXT NOT NULL,
 role_id INTEGER,
 user_id INTEGER
);
CREATE TABLE IF NOT EXISTS reminder_deliveries (
 kind TEXT NOT NULL,
 subject_id INTEGER NOT NULL,
 due INTEGER NOT NULL,
 minutes INTEGER NOT NULL,
 status TEXT NOT NULL,
 retry_at INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(kind,subject_id,due,minutes)
);
{TASK_DM_SCHEMA}
{PROFILE_SCHEMA}
CREATE TABLE IF NOT EXISTS instance (
 id INTEGER PRIMARY KEY CHECK(id=1),
 guild_id INTEGER NOT NULL,
 native_group_id INTEGER REFERENCES groups(id),
 organizer_role_id INTEGER,
 event_role_id INTEGER,
 timezone TEXT,
 default_time TEXT,
 voice_channel_id INTEGER,
 cover BLOB,
 revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE changes (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 correlation TEXT NOT NULL,
 guild_id INTEGER NOT NULL,
 actor_id INTEGER,
 category TEXT NOT NULL,
 operation TEXT NOT NULL,
 object_type TEXT NOT NULL,
 object_id INTEGER NOT NULL,
 revision INTEGER NOT NULL,
 result TEXT NOT NULL DEFAULT 'ok',
 detail TEXT NOT NULL,
 created INTEGER NOT NULL DEFAULT (unixepoch()),
 UNIQUE(object_type,object_id,revision)
);
CREATE INDEX changes_filter ON changes(guild_id,category,created,id);
PRAGMA application_id={APPLICATION_ID};
PRAGMA user_version={FOUNDATION_VERSION};
COMMIT;
"""


class Database:
    def __init__(self, path: Path, *, guild_id: int = 1):
        self.path = path
        self.guild_id = guild_id
        self.lock = asyncio.Lock()
        self.conn = None

    async def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        try:
            version = (await self.conn.execute_fetchall("PRAGMA user_version"))[0][0]
            identity = (await self.conn.execute_fetchall("PRAGMA application_id"))[0][0]
            contents = await self.conn.execute_fetchall(
                "SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
            )
            if version == 0 and not contents and not identity:
                await self.conn.executescript(SCHEMA)
            elif version not in (FOUNDATION_VERSION, *MIGRATIONS) or identity != APPLICATION_ID:
                raise RuntimeError(
                    "Файл несовместим с Julian III. Укажи новый DATABASE_PATH в .env. "
                    f"Версия схемы {version}."
                )
            await self.conn.execute("PRAGMA foreign_keys=ON")
            async with self.transaction() as conn:
                await conn.execute(
                    "INSERT OR IGNORE INTO instance(id,guild_id) VALUES(1,?)", (self.guild_id,)
                )
                guild = (await conn.execute_fetchall("SELECT guild_id FROM instance WHERE id=1"))[0]
                if guild[0] != self.guild_id:
                    raise RuntimeError(
                        "Эта база принадлежит другому серверу. Проверь DATABASE_PATH."
                    )
            await migrate(self)
            if 40304 in MIGRATIONS:
                await self.conn.execute(
                    "UPDATE journal_outbox SET status='uncertain' WHERE status='sending'"
                )
            await self.conn.execute(
                "UPDATE deliveries SET status='uncertain' WHERE status='sending'"
            )
            await self.conn.execute(
                "UPDATE jobs SET status='queued',retry_at=0 WHERE kind='roll_call' "
                "AND status IN ('sending','uncertain')"
            )
            if 40503 in MIGRATIONS:
                await self.conn.execute("""UPDATE jobs SET status='queued',retry_at=0
                WHERE kind IN ('review_setup','review_dm','roll_call_dm','attendance_dm')
                  AND status='sending'""")
            await self.conn.execute("UPDATE jobs SET status='uncertain' WHERE status='sending'")
            await self.conn.execute(
                "UPDATE task_assignment_dm SET status='uncertain' WHERE status='sending'"
            )
            for table in ("event_announcements", "reminder_deliveries"):
                await self.conn.execute(
                    f"UPDATE {table} SET status='uncertain' WHERE status='sending'"
                )
            await self.conn.execute(
                "UPDATE profile_shares SET status='uncertain' WHERE id IN ("
                "SELECT subject_id FROM jobs WHERE kind='share_own' AND status='uncertain')"
            )
            await self.conn.commit()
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
