"""Последовательные обновления одной базы Julian III."""

# Diagnostic history is separate from durable delivery receipts and deduplication keys.
_QUEUE_KEYS = {
    "deliveries": ("id",),
    "journal_outbox": ("id",),
    "jobs": ("id",),
    "task_assignment_dm": ("id",),
    "event_announcements": ("native_id",),
    "reminder_deliveries": ("kind", "subject_id", "due", "minutes"),
}


def _queue_history_triggers():
    for table, columns in _QUEUE_KEYS.items():
        new = "json_array(" + ",".join(f"NEW.{column}" for column in columns) + ")"
        old = "json_array(" + ",".join(f"OLD.{column}" for column in columns) + ")"
        insert = (
            "INSERT OR REPLACE INTO queue_history(source,entry_key,changed_at) "
            f"SELECT '{table}',{new},unixepoch() "
            "WHERE NEW.status NOT IN ('queued','pending','sending');"
        )
        delete = f"DELETE FROM queue_history WHERE source='{table}' AND entry_key={old};"
        yield f"CREATE TRIGGER queue_{table}_insert AFTER INSERT ON {table} BEGIN {insert} END"
        yield (
            f"CREATE TRIGGER queue_{table}_status AFTER UPDATE OF status ON {table} "
            f"WHEN OLD.status IS NOT NEW.status BEGIN {delete} {insert} END"
        )
        yield f"CREATE TRIGGER queue_{table}_delete AFTER DELETE ON {table} BEGIN {delete} END"


def _failure_triggers():
    # A queue receipt owns its alert. Reopening or pruning it cancels pending reports.
    for table, columns in _QUEUE_KEYS.items():
        match = " AND ".join(
            f"{column}=json_extract(NEW.entry_key,'$[{i}]')" for i, column in enumerate(columns)
        )
        yield f"""CREATE TRIGGER alert_{table} AFTER INSERT ON queue_history
            WHEN NEW.source='{table}' AND
                (SELECT failure_channel FROM instance WHERE id=1) IS NOT NULL
            BEGIN
                INSERT INTO failure_alerts(source,entry_key,channel_id,status)
                SELECT NEW.source,NEW.entry_key,(SELECT failure_channel FROM instance WHERE id=1),
                    status FROM {table} WHERE {match}
                    AND status IN ('failed','denied','closed_dm','blocked','uncertain');
            END"""


# Each numbered block is committed together with user_version under BEGIN IMMEDIATE.
JOURNAL_TRIGGER = """CREATE TRIGGER route_journal AFTER INSERT ON changes BEGIN
            INSERT INTO journal_outbox(channel_id,actor_id,operation,object_type,object_id,
                undo_id,fields)
            SELECT journal_channel,NEW.actor_id,NEW.operation,NEW.object_type,NEW.object_id,NEW.id,
            rtrim(coalesce(
              CASE WHEN NEW.object_type IN ('event','task','group') THEN
                   substr(coalesce(json_extract(NEW.detail,'$.title.now'),
                   CASE WHEN json_type(NEW.detail,'$.title')='text'
                       THEN json_extract(NEW.detail,'$.title') END),1,160)
              WHEN NEW.operation='delivery.enqueue' THEN
                   'Получателей: '||json_extract(NEW.detail,'$.recipients') END || ' · ','') ||
              coalesce((SELECT group_concat(key,', ') FROM json_each(NEW.detail)
             WHERE key IN ('title','description','state','deadline','starts','ends',
                'assignees','roles')),''),' ·')
            FROM instance WHERE id=1 AND journal_channel IS NOT NULL;
            DELETE FROM changes WHERE object_type=NEW.object_type AND object_id=NEW.object_id
            AND operation='revision' AND id!=NEW.id;
            UPDATE changes SET actor_id=NULL,category='',operation='revision',detail='{}',
            correlation=''
            WHERE id=NEW.id AND operation NOT IN ('event.archive','event.edit','task.edit',
            'task.archive',
            'group.delete','group.rename','character.delete','character.edit',
            'preset.edit','preset.delete',
            'contribution.edit','contribution.delete','achievement.delete','achievement.edit');
            END"""


MIGRATIONS = {
    40512: (
        """CREATE TABLE late_entries(
        event_id INTEGER REFERENCES events(id) ON DELETE CASCADE,
        native_id INTEGER NOT NULL,user_id INTEGER NOT NULL,joined_at INTEGER NOT NULL,
        PRIMARY KEY(native_id,user_id))""",
    ),
    40511: ("ALTER TABLE instance ADD COLUMN welcome_text TEXT",),
    40510: ("CREATE TABLE welcome_receipts(user_id INTEGER PRIMARY KEY)",),
    40509: (
        "ALTER TABLE events ADD COLUMN mem_meeting INTEGER NOT NULL DEFAULT 0 "
        "CHECK(mem_meeting IN (0,1))",
    ),
    40508: (
        "DROP TRIGGER route_journal",
        JOURNAL_TRIGGER.replace("'task.archive',", "'task.archive','task.move',"),
    ),
    40507: ("ALTER TABLE tasks ADD COLUMN role_assigners TEXT NOT NULL DEFAULT '{}'",),
    40506: (
        "ALTER TABLE instance ADD COLUMN failure_channel INTEGER",
        """CREATE TABLE failure_alerts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,source TEXT NOT NULL,entry_key TEXT NOT NULL,
            channel_id INTEGER NOT NULL,status TEXT NOT NULL,body TEXT,target TEXT,
            retry_at INTEGER NOT NULL DEFAULT 0, UNIQUE(source,entry_key),
            FOREIGN KEY(source,entry_key) REFERENCES queue_history ON DELETE CASCADE)""",
        *_failure_triggers(),
    ),
    40505: (
        """CREATE TABLE queue_history(
            source TEXT NOT NULL, entry_key TEXT NOT NULL, changed_at INTEGER NOT NULL,
            PRIMARY KEY(source,entry_key))""",
        "CREATE INDEX queue_history_expiry ON queue_history(changed_at)",
        # Legacy outcomes lack reliable completion timestamps. Start with a clean history.
        *_queue_history_triggers(),
    ),
    40504: ("ALTER TABLE instance ADD COLUMN publication_role_id INTEGER",),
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
    30502: (
        "ALTER TABLE instance ADD COLUMN setup_role_id INTEGER",
        "ALTER TABLE kudos RENAME TO previous_kudos",
        """CREATE TABLE kudos (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, author_id INTEGER NOT NULL,
            day TEXT NOT NULL, message TEXT NOT NULL, created INTEGER NOT NULL)""",
        "INSERT INTO kudos SELECT rowid,user_id,author_id,day,message,created FROM previous_kudos",
        "DROP TABLE previous_kudos",
        "CREATE INDEX kudos_by_user ON kudos(user_id,created)",
        "CREATE INDEX kudos_by_author ON kudos(author_id,created)",
        "CREATE INDEX kudos_by_pair ON kudos(author_id,user_id,created)",
        """CREATE TABLE faction_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, faction_id INTEGER NOT NULL
            REFERENCES factions ON DELETE CASCADE, name TEXT NOT NULL, name_key TEXT NOT NULL,
            flags INTEGER NOT NULL CHECK(flags BETWEEN 1 AND 31), UNIQUE(faction_id,name_key))""",
        "ALTER TABLE faction_members ADD COLUMN template_id INTEGER "
        "REFERENCES faction_templates(id) ON DELETE SET NULL",
        # Keep a reversible record of conflicting pre-3.5.2 memberships.
        """CREATE TABLE prior_faction_memberships AS SELECT faction_id,user_id,rank FROM (
            SELECT m.*,row_number() OVER (PARTITION BY user_id ORDER BY
                CASE rank WHEN 'owner' THEN 0 WHEN 'leader' THEN 1 WHEN 'member' THEN 3 ELSE 2 END,
                m.rowid) AS priority FROM faction_members m) WHERE priority>1""",
        "INSERT OR REPLACE INTO faction_sync(faction_id,user_id) "
        "SELECT faction_id,user_id FROM prior_faction_memberships",
        "DELETE FROM faction_members WHERE (faction_id,user_id) IN "
        "(SELECT faction_id,user_id FROM prior_faction_memberships)",
        """UPDATE faction_members SET rank='owner' WHERE rowid IN (SELECT row_id FROM
            (SELECT rowid AS row_id, row_number() OVER (PARTITION BY faction_id ORDER BY
                CASE rank WHEN 'leader' THEN 0 WHEN 'member' THEN 2 ELSE 1 END,rowid) AS priority
             FROM faction_members WHERE faction_id NOT IN
                (SELECT faction_id FROM faction_members WHERE rank='owner')) WHERE priority=1)""",
        "CREATE UNIQUE INDEX one_faction_per_member ON faction_members(user_id)",
        """INSERT INTO faction_templates(faction_id,name,name_key,flags)
            SELECT DISTINCT faction_id,CASE rank WHEN 'leader' THEN 'Руководство'
                WHEN 'recruit' THEN 'Приём' ELSE 'Исключение' END,
            CASE rank WHEN 'leader' THEN 'руководство' WHEN 'recruit' THEN 'приём'
                ELSE 'исключение' END,
            CASE rank WHEN 'leader' THEN 15 WHEN 'recruit' THEN 1 ELSE 2 END
            FROM faction_members WHERE rank NOT IN ('owner','member')""",
        """UPDATE faction_members SET template_id=(SELECT t.id FROM faction_templates t
            WHERE t.faction_id=faction_members.faction_id AND t.flags=CASE rank WHEN 'leader'
            THEN 15 WHEN 'recruit' THEN 1 ELSE 2 END),rank='member'
            WHERE rank NOT IN ('owner','member')""",
        "DELETE FROM faction_invites WHERE user_id IN (SELECT user_id FROM faction_members) OR "
        "NOT EXISTS(SELECT 1 FROM faction_members m WHERE m.user_id=inviter AND "
        "m.faction_id=faction_invites.faction_id)",
        "UPDATE factions SET name_key=char(0)||marker WHERE id NOT IN "
        "(SELECT faction_id FROM faction_members)",
        "INSERT OR REPLACE INTO faction_sync(faction_id,user_id) SELECT id,0 FROM factions "
        "WHERE id NOT IN (SELECT faction_id FROM faction_members)",
    ),
    30503: (
        "ALTER TABLE characters ADD COLUMN quote TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE characters ADD COLUMN status TEXT NOT NULL DEFAULT 'alive' "
        "CHECK(status IN ('alive','missing','dead'))",
    ),
    40100: ("ALTER TABLE instance ADD COLUMN bot_feedback_channel INTEGER",),
    40101: (
        "ALTER TABLE instance ADD COLUMN commander_role_id INTEGER",
        "ALTER TABLE instance ADD COLUMN guard_epoch INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE instance ADD COLUMN guard_state TEXT NOT NULL DEFAULT 'idle'",
        """CREATE TABLE role_guard (
            role_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
            granted INTEGER NOT NULL, denied INTEGER NOT NULL,
            step TEXT NOT NULL DEFAULT 'planned',
            PRIMARY KEY(role_id,channel_id)
        )""",
    ),
    40102: (
        "ALTER TABLE reputation_actions ADD COLUMN delta INTEGER",
        "ALTER TABLE reputation_actions ADD COLUMN request_id INTEGER",
        "CREATE UNIQUE INDEX reputation_request ON reputation_actions(request_id) "
        "WHERE request_id IS NOT NULL",
    ),
    40103: (
        """CREATE TABLE manual_marks (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            reason_key TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('present','absent','excused')),
            happened_at INTEGER NOT NULL,
            UNIQUE(user_id,day,reason_key)
        )""",
    ),
    40104: (
        """CREATE TABLE adm_notices (
            kind TEXT NOT NULL CHECK(kind IN ('event','task')), subject_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL, role_id INTEGER, actor_id INTEGER NOT NULL,
            days INTEGER NOT NULL CHECK(days BETWEEN 0 AND 365), next_at INTEGER,
            revision INTEGER NOT NULL, PRIMARY KEY(kind,subject_id)
        )""",
        "CREATE INDEX adm_due ON adm_notices(next_at) WHERE next_at IS NOT NULL",
        """CREATE TRIGGER stop_adm_event AFTER UPDATE OF state,archived ON events
            WHEN NEW.archived OR NEW.state IN ('done','canceled') BEGIN
            DELETE FROM adm_notices WHERE (kind='event' AND subject_id=NEW.id)
            OR (kind='task' AND subject_id IN (SELECT id FROM tasks WHERE event_id=NEW.id));
            END""",
        """CREATE TRIGGER stop_adm_task AFTER UPDATE OF state,archived ON tasks
            WHEN NEW.archived OR NEW.state='done' BEGIN
            DELETE FROM adm_notices WHERE kind='task' AND subject_id=NEW.id;
            END""",
    ),
    40205: (
        "ALTER TABLE events ADD COLUMN project INTEGER NOT NULL DEFAULT 0 CHECK(project IN (0,1))",
        "ALTER TABLE events ADD COLUMN lead_id INTEGER",
        "ALTER TABLE events ADD COLUMN role_ids TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE tasks ADD COLUMN role_ids TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE events ADD COLUMN meeting_revision INTEGER NOT NULL DEFAULT 1",
        """CREATE TABLE meeting_sessions (
            event_id INTEGER PRIMARY KEY REFERENCES events(id), actor_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            sent_revision INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE meeting_invitees (
            event_id INTEGER NOT NULL REFERENCES events(id), revision INTEGER NOT NULL,
            user_id INTEGER NOT NULL, PRIMARY KEY(event_id,revision,user_id))""",
        """CREATE TRIGGER close_meeting AFTER UPDATE OF state,archived ON events
            WHEN NEW.archived OR NEW.state IN ('done','canceled')
            BEGIN DELETE FROM meeting_sessions WHERE event_id=NEW.id; END""",
        """CREATE TABLE meeting_answers (
            event_id INTEGER NOT NULL REFERENCES events(id), user_id INTEGER NOT NULL,
            revision INTEGER NOT NULL, PRIMARY KEY(event_id,user_id))""",
        """CREATE TABLE meeting_proposals (
            id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id),
            revision INTEGER NOT NULL, user_id INTEGER NOT NULL, starts INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'open', UNIQUE(event_id,revision,user_id,starts))""",
        """CREATE TRIGGER invalidate_meeting AFTER UPDATE OF
            starts,lead_id,role_ids,state,archived ON events
            WHEN OLD.starts IS NOT NEW.starts OR OLD.lead_id IS NOT NEW.lead_id
            OR OLD.role_ids != NEW.role_ids OR (OLD.archived AND NOT NEW.archived)
            OR (OLD.state IN ('done','canceled') AND NEW.state NOT IN ('done','canceled'))
            BEGIN UPDATE events SET meeting_revision=meeting_revision+1 WHERE id=NEW.id; END""",
        """CREATE TABLE related_tasks (
            first_id INTEGER REFERENCES tasks(id), second_id INTEGER REFERENCES tasks(id),
            PRIMARY KEY(first_id,second_id), CHECK(first_id<second_id))""",
        "CREATE INDEX related_reverse ON related_tasks(second_id)",
    ),
    # Existing ADM meetings become projects once, when this database crosses 4.2.6.
    40206: (
        """UPDATE events SET project=1 WHERE project=0 AND EXISTS (
            SELECT 1 FROM event_groups eg JOIN groups g ON g.id=eg.group_id
            WHERE eg.event_id=events.id AND g.side='ADM')""",
        """UPDATE deliveries SET status='skipped' WHERE status='queued'
            AND (json_extract(data,'$.source')='meeting' OR
                (json_extract(data,'$.source')='adm_notice'
                 AND json_extract(data,'$.kind')='event'))
            AND json_extract(data,'$.id') IN (SELECT id FROM events WHERE project=1)""",
        "DELETE FROM meeting_sessions WHERE event_id IN (SELECT id FROM events WHERE project=1)",
        "DELETE FROM adm_notices WHERE kind='event' AND subject_id IN "
        "(SELECT id FROM events WHERE project=1)",
    ),
    40503: (
        # Legacy in-flight Discord requests have no receipt marker. Never resend blindly.
        """UPDATE jobs SET status='uncertain' WHERE status='sending' AND kind IN
            ('review_setup','review_dm','roll_call_dm','attendance_dm')""",
        "ALTER TABLE jobs ADD COLUMN started_at INTEGER",
        "ALTER TABLE reputation_actions ADD COLUMN absence_policy TEXT",
        """CREATE TABLE live_roster(native_id INTEGER,user_id INTEGER,
            PRIMARY KEY(native_id,user_id))""",
        """INSERT OR IGNORE INTO live_roster SELECT i.event_id,i.user_id FROM interests i
            JOIN role_events r ON r.id=i.event_id WHERE r.status='active'""",
        """CREATE TABLE pending_declines(native_id INTEGER,user_id INTEGER,removed INTEGER,
            starts INTEGER,PRIMARY KEY(native_id,user_id))""",
        """CREATE TABLE award_details(award_id INTEGER PRIMARY KEY,name TEXT,emoji TEXT,
            description TEXT NOT NULL DEFAULT '',archived INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE event_award_overrides(
            event_id INTEGER REFERENCES events(id) ON DELETE CASCADE,
            user_id INTEGER,granted INTEGER NOT NULL,changed INTEGER NOT NULL,
            actor INTEGER NOT NULL,
            PRIMARY KEY(event_id,user_id))""",
        """CREATE VIEW event_awards AS
            SELECT a.event_id,a.user_id,a.happened_at AS granted_at FROM attendance a
            WHERE a.status='present' AND NOT EXISTS(SELECT 1 FROM event_award_overrides o
            WHERE o.event_id=a.event_id AND o.user_id=a.user_id)
            UNION ALL SELECT event_id,user_id,changed FROM event_award_overrides WHERE granted=1""",
        """CREATE VIEW award_catalog AS
          SELECT a.id,a.name,a.emoji,a.archived,coalesce(d.description,'') AS description,
             a.name_key AS search, NULL AS event_title FROM achievements a
             LEFT JOIN award_details d ON d.award_id=a.id
          UNION ALL SELECT -e.id,coalesce(d.name,e.title),coalesce(d.emoji,'🎟️'),
             coalesce(d.archived,0),coalesce(d.description,''),coalesce(d.name,e.title),e.title
             FROM events e LEFT JOIN award_details d ON d.award_id=-e.id
             WHERE EXISTS(SELECT 1 FROM attendance a WHERE a.event_id=e.id AND a.status='present'
                          UNION ALL SELECT 1 FROM event_award_overrides WHERE event_id=e.id)
             AND EXISTS (SELECT 1 FROM event_groups m JOIN groups g ON g.id=m.group_id
                          WHERE m.event_id=e.id AND g.side='MEM')""",
        """CREATE VIEW earned_awards AS
            SELECT achievement_id AS id,user_id,granted_at FROM achievement_grants
            UNION ALL SELECT -event_id,user_id,granted_at FROM event_awards""",
    ),
    40500: (
        "ALTER TABLE events ADD COLUMN native_location TEXT",
        "ALTER TABLE events ADD COLUMN native_cover TEXT",
        "ALTER TABLE events ADD COLUMN native_snapshot_ready INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE events ADD COLUMN native_created_by_julian INTEGER NOT NULL DEFAULT 0",
        "UPDATE events SET native_created_by_julian=1 WHERE EXISTS "
        "(SELECT 1 FROM event_announcements a WHERE a.native_id=events.discord_id)",
        """CREATE TABLE event_sync_notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            native_id INTEGER NOT NULL,
            changes TEXT NOT NULL,
            created INTEGER NOT NULL DEFAULT (unixepoch()),
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','superseded','silent','publish')),
            decided_by INTEGER
        )""",
        "CREATE UNIQUE INDEX one_event_sync_pending ON event_sync_notices(event_id) "
        "WHERE status='pending'",
    ),
    40401: (
        "ALTER TABLE events ADD COLUMN native_channel_id INTEGER",
        "ALTER TABLE reputation ADD COLUMN venue_restricted INTEGER NOT NULL DEFAULT 0",
        "UPDATE reputation SET next_check=unixepoch()",
        """CREATE TABLE canceled_role_holds (
            native_id INTEGER NOT NULL, user_id INTEGER NOT NULL, until INTEGER NOT NULL,
            PRIMARY KEY(native_id,user_id)
        )""",
        """CREATE TABLE event_voice_overwrites (
            channel_id INTEGER NOT NULL, subject_id INTEGER NOT NULL, kind TEXT NOT NULL,
            before_view INTEGER, before_connect INTEGER, applied_view INTEGER NOT NULL,
            applied_connect INTEGER NOT NULL, PRIMARY KEY(channel_id,subject_id,kind)
        )""",
    ),
    40400: (
        "ALTER TABLE event_closures ADD COLUMN hold_until INTEGER",
        "ALTER TABLE reputation_actions ADD COLUMN rule_key TEXT",
        "ALTER TABLE reputation_actions ADD COLUMN rule_name TEXT",
        "ALTER TABLE reputation_actions ADD COLUMN source_key TEXT",
        "ALTER TABLE reputation_actions ADD COLUMN occurred_at INTEGER",
        "ALTER TABLE reputation_actions ADD COLUMN voided_at INTEGER",
        "ALTER TABLE reputation_actions ADD COLUMN voided_by INTEGER",
        "ALTER TABLE reputation_actions ADD COLUMN void_reason TEXT",
        "ALTER TABLE reputation_actions ADD COLUMN resets_clock INTEGER NOT NULL DEFAULT 0",
        "CREATE UNIQUE INDEX rep_active_source ON reputation_actions(user_id,source_key) "
        "WHERE rule_key IS NOT NULL AND source_key IS NOT NULL AND voided_at IS NULL",
        "CREATE INDEX rep_effective_entries ON reputation_actions(user_id,occurred_at) "
        "WHERE rule_key IS NOT NULL",
        """CREATE TABLE reputation_policy (
            id INTEGER PRIMARY KEY CHECK(id=1), values_json TEXT NOT NULL DEFAULT '{}',
            revision INTEGER NOT NULL DEFAULT 0, migrated_at INTEGER NOT NULL DEFAULT (unixepoch())
        )""",
        "INSERT INTO reputation_policy(id) VALUES(1)",
        """CREATE TABLE reputation_baseline (
            user_id INTEGER PRIMARY KEY, adjustment INTEGER NOT NULL, blocked_until INTEGER,
            start_score INTEGER NOT NULL DEFAULT 70
        )""",
        "INSERT INTO reputation_baseline(user_id,adjustment,blocked_until) "
        "SELECT user_id,score+coalesce((SELECT sum(amount) FROM moderation_cases c "
        "WHERE c.user_id=r.user_id AND c.kind='points' AND c.closed IS NULL "
        "AND (c.until IS NULL OR c.until>unixepoch())),0),"
        "CASE WHEN blocked_until>unixepoch() AND NOT EXISTS (SELECT 1 FROM moderation_cases c "
        "WHERE c.user_id=r.user_id AND c.kind='ban' AND c.closed IS NULL "
        "AND c.until=r.blocked_until) THEN blocked_until END FROM reputation r",
        "UPDATE reputation SET score=max(0,min(100,70+score)),next_check=unixepoch()",
        """CREATE TABLE reputation_rules (
            key TEXT PRIMARY KEY, name TEXT NOT NULL, trigger TEXT NOT NULL,
            delta INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            revision INTEGER NOT NULL DEFAULT 0
        )""",
        """CREATE TABLE event_admissions (
            event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL, actor_id INTEGER NOT NULL, created INTEGER NOT NULL,
            PRIMARY KEY(event_id,user_id)
        )""",
    ),
    40308: (
        "ALTER TABLE moderation_cases ADD COLUMN category TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE moderation_cases ADD COLUMN category_key TEXT NOT NULL DEFAULT ''",
        """CREATE TABLE standalone_contributions (
            user_id INTEGER NOT NULL,
            type_id INTEGER REFERENCES contribution_types(id),
            legacy_kind TEXT,
            actor_id INTEGER NOT NULL,
            CHECK ((type_id IS NULL) != (legacy_kind IS NULL)),
            UNIQUE (user_id,type_id),
            UNIQUE (user_id,legacy_kind)
        )""",
    ),
    40307: (
        "ALTER TABLE instance ADD COLUMN curator_user_id INTEGER",
        "ALTER TABLE instance ADD COLUMN legacy_setup_role_id INTEGER",
        "UPDATE instance SET legacy_setup_role_id=setup_role_id, "
        "setup_role_id=CASE WHEN setup_role_id IS NULL OR setup_role_id=commander_role_id "
        "THEN commander_role_id END",
    ),
    40306: (
        "ALTER TABLE instance ADD COLUMN support_forum_id INTEGER",
        "ALTER TABLE instance ADD COLUMN support_roles TEXT NOT NULL DEFAULT '[]'",
        """CREATE TABLE support_threads (
            user_id INTEGER PRIMARY KEY,
            forum_id INTEGER NOT NULL,
            thread_id INTEGER UNIQUE,
            notified INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE TABLE support_receipts (message_id INTEGER PRIMARY KEY)",
    ),
    40304: (
        "ALTER TABLE instance ADD COLUMN journal_channel INTEGER",
        "ALTER TABLE instance ADD COLUMN denied_channel_id INTEGER",
        "UPDATE instance SET denied_channel_id=(SELECT denied_channel FROM settings WHERE id=1)",
        "ALTER TABLE events ADD COLUMN native_pristine INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE events ADD COLUMN native_completed INTEGER NOT NULL DEFAULT 0",
        """UPDATE events SET native_pristine=EXISTS(SELECT 1 FROM audit a WHERE a.event_id=events.id
            AND a.action='discord.import' AND json_extract(a.detail,'$.id')=events.discord_id)
            AND NOT EXISTS(SELECT 1 FROM audit a WHERE a.event_id=events.id AND
            (a.actor_id IS NOT NULL OR a.action NOT IN ('discord.import','discord.update'))),
            native_completed=EXISTS(SELECT 1 FROM audit a WHERE a.event_id=events.id
            AND a.action IN ('discord.import','discord.update')
            AND json_extract(a.detail,'$.status')='completed')""",
        "DELETE FROM audit WHERE action NOT IN ('note','task.block')",
        """CREATE TRIGGER native_facts AFTER INSERT ON audit BEGIN
            UPDATE events SET native_pristine=CASE WHEN NEW.action='discord.import'
            AND NEW.actor_id IS NULL THEN 1
            WHEN NEW.action='discord.update' AND NEW.actor_id IS NULL
            THEN native_pristine ELSE 0 END,
            native_completed=native_completed OR (NEW.action IN ('discord.import','discord.update')
            AND json_extract(NEW.detail,'$.status') IS 'completed') WHERE id=NEW.event_id;
            DELETE FROM audit WHERE id=NEW.id AND action NOT IN ('note','task.block');
            END""",
        """CREATE TABLE journal_outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            actor_id INTEGER, operation TEXT NOT NULL, object_type TEXT NOT NULL, object_id INTEGER,
            created INTEGER NOT NULL DEFAULT (unixepoch()), undo_id INTEGER, fields TEXT,
            status TEXT NOT NULL DEFAULT 'queued', retry_at INTEGER NOT NULL DEFAULT 0)""",
        "CREATE INDEX journal_pending ON journal_outbox(status,retry_at,id)",
        # Keep only undo snapshots and one version counter per object.
        """DELETE FROM changes WHERE id NOT IN (SELECT max(id) FROM changes
            GROUP BY object_type,object_id)""",
        """UPDATE changes SET actor_id=NULL,category='',operation='revision',detail='{}',
            correlation=''
            WHERE operation NOT IN ('event.archive','event.edit','task.edit',
            'task.archive',
            'group.delete','group.rename','character.delete','character.edit',
            'preset.edit','preset.delete',
            'contribution.edit','contribution.delete','achievement.delete','achievement.edit')
            OR created<=unixepoch()-86400*(SELECT undo_days FROM instance WHERE id=1)""",
        JOURNAL_TRIGGER,
        """CREATE TRIGGER delivery_result AFTER UPDATE OF status ON deliveries
            WHEN NEW.status IN ('sent','failed','uncertain','denied','closed_dm')
            AND OLD.status!=NEW.status
            BEGIN INSERT INTO journal_outbox(channel_id,actor_id,operation,object_type,object_id)
            SELECT journal_channel,NEW.actor_id,'delivery.'||NEW.status,'delivery',NEW.id
            FROM instance
            WHERE id=1 AND journal_channel IS NOT NULL; END""",
        """CREATE TRIGGER community_receipt AFTER UPDATE OF status ON jobs
            WHEN NEW.status='sent' AND OLD.status!='sent' AND NEW.kind NOT LIKE 'moderation_%'
            BEGIN INSERT INTO journal_outbox(channel_id,operation,object_type,object_id)
            SELECT journal_channel,'send.'||NEW.kind,'job',NEW.id FROM instance
            WHERE id=1 AND journal_channel IS NOT NULL; END""",
        """CREATE TRIGGER task_receipt AFTER UPDATE OF status ON task_assignment_dm
            WHEN NEW.status='sent' AND OLD.status!='sent'
            BEGIN INSERT INTO journal_outbox(channel_id,actor_id,operation,object_type,object_id)
            SELECT journal_channel,NEW.actor_id,'task.notify','task',NEW.task_id FROM instance
            WHERE id=1 AND journal_channel IS NOT NULL; END""",
        """CREATE TRIGGER reminder_receipt AFTER UPDATE OF status ON reminder_deliveries
            WHEN NEW.status='sent' AND OLD.status!='sent'
            BEGIN INSERT INTO journal_outbox(channel_id,operation,object_type,object_id)
            SELECT journal_channel,'reminder.send','reminder',NEW.subject_id FROM instance
            WHERE id=1 AND journal_channel IS NOT NULL; END""",
        "CREATE INDEX mod_expiry ON moderation_cases(until) WHERE closed IS NULL",
    ),
    40303: (
        "ALTER TABLE instance ADD COLUMN moderation_roles TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE instance ADD COLUMN moderation_channel INTEGER",
        """CREATE TABLE moderation_cases(
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, actor_id INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('watch','violation','warning','points','ban')),
            parent INTEGER REFERENCES moderation_cases(id), reason TEXT NOT NULL,
            public INTEGER NOT NULL DEFAULT 0, amount INTEGER NOT NULL DEFAULT 0,
            until INTEGER, closed INTEGER, created INTEGER NOT NULL, revision INTEGER NOT NULL)""",
        "CREATE INDEX cases_member ON moderation_cases(user_id,id)",
        """CREATE TABLE moderation_history(id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL
            REFERENCES moderation_cases(id), actor_id INTEGER, action TEXT NOT NULL,
            detail TEXT NOT NULL, created INTEGER NOT NULL, token INTEGER NOT NULL UNIQUE)""",
    ),
    40301: ("ALTER TABLE adm_notices ADD COLUMN delay_minutes INTEGER NOT NULL DEFAULT 0",),
    40300: ("ALTER TABLE interests ADD COLUMN joined_at INTEGER",),
    40208: (
        "INSERT INTO entity_sequences SELECT 'event',coalesce(max(id),0) FROM events",
        "INSERT INTO entity_sequences SELECT 'task',coalesce(max(id),0) FROM tasks",
        """CREATE TABLE meeting_minutes (
            event_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
            revision INTEGER NOT NULL, summary TEXT NOT NULL)""",
        """CREATE TABLE native_purges (
            native_id INTEGER PRIMARY KEY, retry_at INTEGER NOT NULL DEFAULT 0)""",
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
                if target == 40503:
                    from .profiles import migrate_contributions

                    await migrate_contributions(conn)
                if target == 40400:
                    from .reputation import migrate_baselines

                    await migrate_baselines(conn)
                await conn.execute(f"PRAGMA user_version={target}")
