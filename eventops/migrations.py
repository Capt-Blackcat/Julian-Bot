"""Последовательные обновления одной базы Julian III."""

# Each numbered block is committed together with user_version under BEGIN IMMEDIATE.
MIGRATIONS = {
    30102: (
        "ALTER TABLE tasks ADD COLUMN conclusion TEXT "
        "CHECK(conclusion IS NULL OR conclusion IN ('completed','canceled'))",
        "UPDATE tasks SET state='todo' WHERE state='blocked'",
        """CREATE TABLE clones(
            token TEXT PRIMARY KEY, actor_id INTEGER NOT NULL, kind TEXT NOT NULL,
            source_id INTEGER NOT NULL, result_id INTEGER NOT NULL, fingerprint TEXT NOT NULL,
            created INTEGER NOT NULL DEFAULT (unixepoch()))""",
        "CREATE INDEX clones_actor_time ON clones(actor_id,created)",
        """CREATE TABLE native_starts(
            native_id INTEGER PRIMARY KEY,
            scheduled_for INTEGER NOT NULL,
            outcome TEXT NOT NULL,
            retry_at INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX events_native_due ON events(starts,discord_id) "
        "WHERE archived=0 AND discord_id IS NOT NULL",
    ),
    30104: (
        "ALTER TABLE events ADD COLUMN creator_id INTEGER",
        "ALTER TABLE events ADD COLUMN created INTEGER",
        "ALTER TABLE tasks ADD COLUMN created INTEGER",
        "UPDATE events SET (creator_id,created)=(SELECT actor_id,created FROM audit "
        "WHERE event_id=events.id AND action='event.create' ORDER BY id LIMIT 1)",
        "UPDATE tasks SET created=(SELECT created FROM audit WHERE task_id=tasks.id "
        "AND action='task.create' ORDER BY id LIMIT 1)",
        "CREATE TRIGGER event_created AFTER INSERT ON events WHEN NEW.created IS NULL "
        "BEGIN UPDATE events SET created=unixepoch() WHERE id=NEW.id; END",
        "CREATE TRIGGER task_created AFTER INSERT ON tasks WHEN NEW.created IS NULL "
        "BEGIN UPDATE tasks SET created=unixepoch() WHERE id=NEW.id; END",
        "ALTER TABLE tasks ADD COLUMN reminder_mode TEXT NOT NULL DEFAULT 'off' "
        "CHECK(reminder_mode IN ('off','custom','group'))",
        "ALTER TABLE tasks ADD COLUMN reminder_group INTEGER REFERENCES groups(id)",
        "ALTER TABLE tasks ADD COLUMN reminder_config TEXT",
        "ALTER TABLE groups ADD COLUMN task_reminders TEXT",
        """CREATE TABLE deliveries (
            id INTEGER PRIMARY KEY, operation TEXT NOT NULL, actor_id INTEGER NOT NULL,
            kind TEXT NOT NULL, target INTEGER NOT NULL, data TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
            retry_at INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL DEFAULT (unixepoch()),
            UNIQUE(operation, kind, target)
        )""",
        "CREATE INDEX deliveries_ready ON deliveries(retry_at,id) WHERE status='queued'",
        "CREATE INDEX deliveries_quota ON deliveries(actor_id,created)",
        """CREATE TABLE task_links (
            token TEXT PRIMARY KEY, guild_id INTEGER NOT NULL,
            task_id INTEGER NOT NULL REFERENCES tasks(id), recipient INTEGER NOT NULL,
            expires INTEGER NOT NULL
        )""",
    ),
}

SCHEMA_VERSION = max(MIGRATIONS)


async def migrate(db):
    async with db.transaction() as conn:
        version = (await conn.execute_fetchall("PRAGMA user_version"))[0][0]
        for target, statements in sorted(MIGRATIONS.items()):
            if version < target:
                for sql in statements:
                    await conn.execute(sql)
                await conn.execute(f"PRAGMA user_version={target}")
