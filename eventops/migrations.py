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
    30107: (
        "ALTER TABLE achievements ADD COLUMN archived INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE instance ADD COLUMN rep_first INTEGER NOT NULL DEFAULT 14",
        "ALTER TABLE instance ADD COLUMN rep_extra INTEGER NOT NULL DEFAULT 7",
        "ALTER TABLE instance ADD COLUMN rep_max INTEGER NOT NULL DEFAULT 90",
        "CREATE TABLE managed_roles(role_id INTEGER PRIMARY KEY)",
        "ALTER TABLE attendance ADD COLUMN additional INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE characters ADD COLUMN revision INTEGER NOT NULL DEFAULT 0",
        """CREATE TABLE character_creations (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            created INTEGER NOT NULL DEFAULT (unixepoch()))""",
        "CREATE INDEX character_daily_limit ON character_creations(user_id,day)",
        """CREATE TABLE contribution_types (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL,
            emoji TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0,
            legacy_key TEXT UNIQUE
        )""",
        "CREATE UNIQUE INDEX contribution_names ON contribution_types(name_key) WHERE archived=0",
        """CREATE TABLE contribution_grants (
            event_id INTEGER NOT NULL REFERENCES events(id),
            user_id INTEGER NOT NULL,
            type_id INTEGER NOT NULL REFERENCES contribution_types(id),
            actor_id INTEGER NOT NULL,
            PRIMARY KEY(event_id,user_id,type_id)
        )""",
        "CREATE INDEX contributions_by_user ON contribution_grants(user_id,event_id)",
        """CREATE TABLE profile_presets (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            name_key TEXT NOT NULL,
            layout TEXT NOT NULL,
            UNIQUE(user_id,name_key)
        )""",
        """CREATE TABLE profile_shares (
            id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL, kind TEXT NOT NULL, target INTEGER NOT NULL,
            day TEXT NOT NULL, card_id INTEGER NOT NULL REFERENCES public_cards(id),
            status TEXT NOT NULL DEFAULT 'queued'
        )""",
        "CREATE INDEX profile_shares_quota ON profile_shares(user_id,day,kind,target)",
    ),
    30200: (
        "ALTER TABLE public_cards ADD COLUMN channel_id INTEGER",
        """CREATE TABLE feedback_template (
            id INTEGER PRIMARY KEY CHECK(id=1), channel INTEGER NOT NULL,
            history INTEGER, tag INTEGER, topic TEXT, anonymous INTEGER NOT NULL,
            comment_required INTEGER NOT NULL
        )""",
        "ALTER TABLE jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE instance ADD COLUMN undo_days INTEGER NOT NULL DEFAULT 30 "
        "CHECK(undo_days BETWEEN 1 AND 90)",
        "ALTER TABLE instance ADD COLUMN audit_days INTEGER NOT NULL DEFAULT 90 "
        "CHECK(audit_days BETWEEN 30 AND 365)",
        "ALTER TABLE instance ADD COLUMN feedback_days INTEGER NOT NULL DEFAULT 30 "
        "CHECK(feedback_days BETWEEN 1 AND 90)",
        """CREATE TABLE undone (
            original_id INTEGER PRIMARY KEY,
            actor_id INTEGER NOT NULL,
            reverted INTEGER NOT NULL DEFAULT (unixepoch()),
            reason TEXT NOT NULL
        )""",
        "ALTER TABLE feedback ADD COLUMN revision INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE feedback ADD COLUMN message_id INTEGER",
        "ALTER TABLE feedback ADD COLUMN posted_version INTEGER NOT NULL DEFAULT 0",
        "CREATE INDEX changes_actor ON changes(guild_id,actor_id,created,id)",
        "CREATE INDEX changes_date ON changes(guild_id,created,id)",
        """CREATE TABLE feedback_config (
            event_id INTEGER PRIMARY KEY REFERENCES events(id),
            channel INTEGER NOT NULL,
            history INTEGER,
            tag INTEGER,
            anonymous INTEGER NOT NULL DEFAULT 1,
            comment_required INTEGER NOT NULL DEFAULT 0,
            approved_by INTEGER NOT NULL,
            topic TEXT
        )""",
    ),
    30300: (
        "CREATE TABLE entity_sequences(kind TEXT PRIMARY KEY, last_id INTEGER NOT NULL)",
        "INSERT INTO entity_sequences SELECT 'character',coalesce(max(id),0) FROM characters",
        "INSERT INTO entity_sequences SELECT 'preset',coalesce(max(id),0) FROM profile_presets",
        "CREATE INDEX task_links_expiry ON task_links(expires)",
        "CREATE INDEX jobs_retention ON jobs(status,id)",
        "CREATE INDEX profile_shares_status ON profile_shares(status,id)",
        "ALTER TABLE reminder_deliveries ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE event_announcements ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
    ),
    30301: (
        "ALTER TABLE instance ADD COLUMN restriction_role_id INTEGER",
        """CREATE TABLE group_event_reminders (
            group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK(kind IN ('discord','internal','event_deadline')),
            channel_id INTEGER NOT NULL,
            offsets TEXT NOT NULL,
            role_id INTEGER,
            PRIMARY KEY(group_id,kind)
        )""",
    ),
    30400: ("ALTER TABLE events ADD COLUMN reminder_offsets TEXT",),
    30401: (
        """ALTER TABLE instance ADD COLUMN review_criteria TEXT NOT NULL
           DEFAULT '["Общая оценка","Организация"]'""",
        """CREATE TABLE review_forms (
            event_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
            criteria TEXT NOT NULL
        )""",
        """INSERT INTO review_forms SELECT event_id,
           '["Общая","Техника","Сюжет","Маппинг","Организация"]'
           FROM event_closures JOIN events ON events.id=event_closures.event_id""",
    ),
    30402: (
        """CREATE TABLE muted_event_reminders (
            native_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY(native_id,user_id)
        )""",
        """INSERT OR IGNORE INTO jobs(key,kind,subject_id,data)
           SELECT 'review-setup:'||event_id,'review_setup',event_id,'{}' FROM event_closures
           WHERE recorded_at IS NOT NULL AND feedback_thread IS NULL
           AND closed_at+(SELECT feedback_days FROM instance WHERE id=1)*86400>unixepoch()
           AND EXISTS(SELECT 1 FROM attendance a WHERE a.event_id=event_closures.event_id
                      AND a.status='present')""",
        """UPDATE jobs SET status='queued',retry_at=0,attempts=0 WHERE kind='review_setup'
           AND status IN ('queued','blocked','skipped') AND subject_id IN
           (SELECT event_id FROM event_closures WHERE recorded_at IS NOT NULL
            AND feedback_thread IS NULL AND closed_at+
            (SELECT feedback_days FROM instance WHERE id=1)*86400>unixepoch())""",
    ),
    30500: (
        """CREATE TABLE factions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
            color INTEGER NOT NULL CHECK(color BETWEEN 0 AND 16777215), role_id INTEGER UNIQUE,
            marker TEXT NOT NULL UNIQUE, creating INTEGER NOT NULL DEFAULT 0
        )""",
        """CREATE TABLE faction_members (
            faction_id INTEGER NOT NULL REFERENCES factions ON DELETE CASCADE,
            user_id INTEGER NOT NULL, rank TEXT NOT NULL
            CHECK(rank IN ('owner','leader','recruit','remove','member')),
            PRIMARY KEY(faction_id,user_id))""",
        "CREATE UNIQUE INDEX faction_owner ON faction_members(faction_id) WHERE rank='owner'",
        """CREATE TABLE faction_invites (
            faction_id INTEGER NOT NULL REFERENCES factions ON DELETE CASCADE,
            user_id INTEGER NOT NULL, inviter INTEGER NOT NULL,
            PRIMARY KEY(faction_id,user_id))""",
        """CREATE TABLE faction_sync (
            faction_id INTEGER NOT NULL REFERENCES factions ON DELETE CASCADE,
            user_id INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
            retry_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(faction_id,user_id))""",
    ),
    30501: (
        "ALTER TABLE announcement_defaults RENAME TO previous_announcement_defaults",
        """CREATE TABLE announcement_defaults (
            id INTEGER PRIMARY KEY CHECK(id=1), channel_id INTEGER NOT NULL, role_id INTEGER)""",
        "INSERT INTO announcement_defaults SELECT id,channel_id,role_id "
        "FROM previous_announcement_defaults",
        "DROP TABLE previous_announcement_defaults",
        "ALTER TABLE event_announcements RENAME TO previous_event_announcements",
        """CREATE TABLE event_announcements (
            native_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id),
            channel_id INTEGER NOT NULL, role_id INTEGER, status TEXT NOT NULL DEFAULT 'pending',
            next_attempt INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0)""",
        "INSERT INTO event_announcements SELECT native_id,event_id,channel_id,role_id,"
        "status,next_attempt,attempts FROM previous_event_announcements",
        "DROP TABLE previous_event_announcements",
        "ALTER TABLE reminder_settings ADD COLUMN send_dm INTEGER NOT NULL DEFAULT 0 "
        "CHECK(send_dm IN (0,1))",
        "ALTER TABLE group_event_reminders ADD COLUMN send_dm INTEGER NOT NULL DEFAULT 0 "
        "CHECK(send_dm IN (0,1))",
        "UPDATE reminder_settings SET send_dm=1 WHERE kind='discord'",
        "UPDATE group_event_reminders SET send_dm=1 WHERE kind='discord'",
        """CREATE TABLE muted_planner_reminders (
            event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL, PRIMARY KEY(event_id,user_id))""",
        """CREATE TABLE publication_requests (
            event_id INTEGER PRIMARY KEY REFERENCES events(id), token TEXT NOT NULL UNIQUE,
            actor INTEGER NOT NULL, previous_id INTEGER, native_id INTEGER UNIQUE,
            title TEXT NOT NULL, starts INTEGER NOT NULL, ends INTEGER NOT NULL,
            open_end INTEGER NOT NULL, channel_id INTEGER, role_id INTEGER,
            created INTEGER NOT NULL DEFAULT(unixepoch()), uncertain INTEGER NOT NULL DEFAULT 0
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
