import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from .community_db import PROFILE_SCHEMA, TASK_DM_SCHEMA
from .domain import DEFAULT_GROUPS, group_key, register_group

GROUP_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS groups (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        name_key TEXT NOT NULL UNIQUE,
        archived INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS event_groups (
        event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        group_id INTEGER NOT NULL REFERENCES groups(id),
        PRIMARY KEY(event_id, group_id)
    )""",
    "CREATE INDEX IF NOT EXISTS event_groups_by_group ON event_groups(group_id, event_id)",
)
GROUP_SEEDS = ", ".join(f"('{name}','{group_key(name)}')" for name in DEFAULT_GROUPS)
SCHEMA_VERSION = 10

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
{{group_seed}}
PRAGMA user_version={SCHEMA_VERSION};
COMMIT;
"""


class Database:
    def __init__(self, path: Path, statistics_path: Path | None = None):
        self.path = path
        self.statistics_path = statistics_path or path.with_suffix(".profiles.sqlite3")
        self.lock = asyncio.Lock()
        self.conn = None

    async def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        try:
            version = (await self.conn.execute_fetchall("PRAGMA user_version"))[0][0]
            if version not in (0, 4, 5, 6, 7, 8, 9, SCHEMA_VERSION):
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
            if version in (4, 5, 6):
                await self.migrate_events()
            if version in (4, 5, 6, 7):
                await self.migrate_notifications()
            if 4 <= version <= 8:
                await self.migrate_task_assigners()
            seeds = ""
            if version == 0:
                seeds = (
                    f"INSERT INTO groups(name,name_key) VALUES {GROUP_SEEDS} "
                    "ON CONFLICT DO NOTHING;"
                )
            if self.path.resolve() == self.statistics_path.resolve():
                raise ValueError("DATABASE_PATH и STATISTICS_DATABASE_PATH должны различаться.")
            self.statistics_path.parent.mkdir(parents=True, exist_ok=True)
            await self.conn.execute("ATTACH DATABASE ? AS profiles", (str(self.statistics_path),))
            profile_version = (await self.conn.execute_fetchall("PRAGMA profiles.user_version"))[0][
                0
            ]
            if profile_version not in (0, 1):
                raise RuntimeError(f"Неизвестная версия базы профилей: {profile_version}.")
            await self.conn.executescript(SCHEMA.replace("{group_seed}", seeds))
            await self.conn.executescript(PROFILE_SCHEMA)
            await self.conn.execute(
                "UPDATE profiles.jobs SET status='uncertain' WHERE status='sending'"
            )
            await self.conn.execute(
                "UPDATE task_assignment_dm SET status='uncertain' WHERE status='sending'"
            )
            await self.conn.commit()
        except BaseException:
            await self.close()
            raise

    async def migrate_events(self):
        # Keep child tables and event IDs while replacing the old NOT NULL columns.
        await self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            async with self.transaction() as conn:
                version = (await conn.execute_fetchall("PRAGMA user_version"))[0][0]
                if version >= 7:
                    return
                description = "description" if version >= 5 else "''"
                deadline = "deadline" if version >= 6 else "NULL"
                fields = "id,title,starts,ends,state,owner_id,discord_id,open_end,archived"
                old_groups = await conn.execute_fetchall("SELECT id,group_name FROM events")
                await conn.execute(f"CREATE TABLE events_v7 ({EVENT_COLUMNS})")
                await conn.execute(
                    f"INSERT INTO events_v7({fields},description,deadline) "
                    f"SELECT {fields},{description},{deadline} FROM events"
                )
                await conn.execute("DROP TABLE events")
                await conn.execute("ALTER TABLE events_v7 RENAME TO events")
                await conn.execute("CREATE INDEX events_dates ON events(archived, starts, ends)")
                for statement in GROUP_SCHEMA:
                    await conn.execute(statement)
                group_ids = {
                    group_key(name): (await register_group(conn, name))["id"]
                    for name in DEFAULT_GROUPS
                }
                memberships = []
                for event_id, name in old_groups:
                    name = " ".join(name.split())
                    if not name:
                        continue
                    key = group_key(name)
                    if key not in group_ids:
                        group_ids[key] = (await register_group(conn, name))["id"]
                    memberships.append((event_id, group_ids[key]))
                await conn.executemany(
                    "INSERT INTO event_groups(event_id,group_id) VALUES(?,?)", memberships
                )
                await conn.execute("DROP TABLE IF EXISTS event_publish_defaults")
                violations = await conn.execute_fetchall("PRAGMA foreign_key_check")
                if violations:
                    raise RuntimeError("Нарушены связи в базе. Обновление отменено.")
                await conn.execute("PRAGMA user_version=7")
        finally:
            await self.conn.execute("PRAGMA foreign_keys=ON")

    async def migrate_notifications(self):
        async with self.transaction() as conn:
            group_columns = await conn.execute_fetchall("PRAGMA table_info(groups)")
            if "archived" not in {row["name"] for row in group_columns}:
                await conn.execute("ALTER TABLE groups ADD archived INTEGER NOT NULL DEFAULT 0")
            task_columns = await conn.execute_fetchall("PRAGMA table_info(tasks)")
            if task_columns and "creator_id" not in {row["name"] for row in task_columns}:
                await conn.execute("ALTER TABLE tasks ADD creator_id INTEGER")
                await conn.execute(
                    "ALTER TABLE tasks ADD reminders_enabled INTEGER NOT NULL DEFAULT 1"
                )
                await conn.execute(
                    "UPDATE tasks SET creator_id=(SELECT actor_id FROM audit "
                    "WHERE task_id=tasks.id AND action='task.create' ORDER BY id LIMIT 1)"
                )

    async def migrate_task_assigners(self):
        async with self.transaction() as conn:
            columns = await conn.execute_fetchall("PRAGMA table_info(task_assignees)")
            if not columns or "assigned_by" in {row["name"] for row in columns}:
                return
            await conn.execute("ALTER TABLE task_assignees ADD assigned_by INTEGER")
            await conn.execute(
                """UPDATE task_assignees AS assignment SET assigned_by=(
                    SELECT entry.actor_id FROM audit AS entry
                    WHERE entry.task_id=assignment.task_id
                    AND entry.action IN ('task.create','task.edit','task.block')
                    AND EXISTS (
                        SELECT 1 FROM json_each(entry.detail, CASE entry.action
                            WHEN 'task.create' THEN '$.assignees' ELSE '$.assignees.now' END)
                        WHERE value=assignment.user_id
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM json_each(entry.detail, '$.assignees.was')
                        WHERE value=assignment.user_id
                    )
                    ORDER BY entry.id DESC LIMIT 1
                )"""
            )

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
