import json

TASK_DM_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_assignment_dm (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
 user_id INTEGER NOT NULL,
 actor_id INTEGER,
 status TEXT NOT NULL DEFAULT 'queued',
 UNIQUE(task_id,user_id)
);
CREATE INDEX IF NOT EXISTS task_assignment_dm_ready ON task_assignment_dm(id)
 WHERE status='queued';
"""

PROFILE_SCHEMA = """
PRAGMA profiles.journal_mode=WAL;
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS profiles.settings (
 id INTEGER PRIMARY KEY CHECK(id=1),
 restriction_role INTEGER NOT NULL,
 feedback_channel INTEGER NOT NULL,
 feedback_log INTEGER NOT NULL,
 denied_channel INTEGER,
 forum_tag INTEGER
);
CREATE TABLE IF NOT EXISTS profiles.event_closures (
 event_id INTEGER PRIMARY KEY,
 frozen_at INTEGER NOT NULL,
 closed_at INTEGER,
 recorded_at INTEGER,
 recorded_by INTEGER,
 feedback_thread INTEGER
);
CREATE TABLE IF NOT EXISTS profiles.roster (
 event_id INTEGER NOT NULL REFERENCES event_closures(event_id),
 user_id INTEGER NOT NULL,
 PRIMARY KEY(event_id,user_id)
);
CREATE TABLE IF NOT EXISTS profiles.attendance (
 event_id INTEGER NOT NULL REFERENCES event_closures(event_id),
 user_id INTEGER NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('present','absent','excused')),
 happened_at INTEGER NOT NULL,
 actor_id INTEGER NOT NULL,
 reason TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(event_id,user_id)
);
CREATE INDEX IF NOT EXISTS profiles.attendance_by_user ON attendance(user_id,happened_at,event_id);
CREATE TABLE IF NOT EXISTS profiles.reputation (
 user_id INTEGER PRIMARY KEY,
 score INTEGER NOT NULL DEFAULT 0,
 strikes INTEGER NOT NULL DEFAULT 0,
 blocked_until INTEGER,
 next_check INTEGER,
 applied_role INTEGER
);
CREATE INDEX IF NOT EXISTS profiles.reputation_due ON reputation(next_check)
 WHERE next_check IS NOT NULL;
CREATE TABLE IF NOT EXISTS profiles.reputation_actions (
 id INTEGER PRIMARY KEY,
 user_id INTEGER NOT NULL,
 actor_id INTEGER NOT NULL,
 event_id INTEGER,
 action TEXT NOT NULL,
 reason TEXT NOT NULL,
 created INTEGER NOT NULL,
 manual_until INTEGER
);
CREATE INDEX IF NOT EXISTS profiles.reputation_actions_by_user
 ON reputation_actions(user_id,action,id);
CREATE TABLE IF NOT EXISTS profiles.feedback (
 id INTEGER PRIMARY KEY,
 event_id INTEGER NOT NULL REFERENCES event_closures(event_id),
 user_id INTEGER NOT NULL,
 anonymous INTEGER NOT NULL,
 ratings TEXT NOT NULL,
 comment TEXT NOT NULL,
 UNIQUE(event_id,user_id)
);
CREATE TABLE IF NOT EXISTS profiles.jobs (
 id INTEGER PRIMARY KEY,
 key TEXT NOT NULL UNIQUE,
 kind TEXT NOT NULL,
 subject_id INTEGER NOT NULL,
 user_id INTEGER,
 data TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued',
 retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS profiles.jobs_ready ON jobs(retry_at,id) WHERE status='queued';
CREATE INDEX IF NOT EXISTS profiles.jobs_subject ON jobs(kind,subject_id,status);

CREATE TABLE IF NOT EXISTS profiles.preferences (
 user_id INTEGER PRIMARY KEY,
 group_ids TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles.characters (
 id INTEGER PRIMARY KEY,
 user_id INTEGER NOT NULL,
 name TEXT NOT NULL,
 name_key TEXT NOT NULL,
 emoji TEXT NOT NULL,
 story TEXT NOT NULL,
 UNIQUE(user_id,name_key)
);
CREATE TABLE IF NOT EXISTS profiles.event_credits (
 event_id INTEGER NOT NULL,
 user_id INTEGER NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('organizer','mapper','actor','other')),
 actor_id INTEGER NOT NULL,
 PRIMARY KEY(event_id,user_id,kind)
);
CREATE INDEX IF NOT EXISTS profiles.event_credits_by_user ON event_credits(user_id,event_id);
CREATE TABLE IF NOT EXISTS profiles.stat_corrections (
 event_id INTEGER NOT NULL,
 user_id INTEGER NOT NULL,
 kind TEXT NOT NULL,
 included INTEGER NOT NULL,
 actor_id INTEGER NOT NULL,
 reason TEXT NOT NULL,
 PRIMARY KEY(event_id,user_id,kind)
);
CREATE INDEX IF NOT EXISTS profiles.stat_corrections_by_user ON stat_corrections(user_id,event_id);
CREATE TABLE IF NOT EXISTS profiles.achievements (
 id INTEGER PRIMARY KEY,
 name TEXT NOT NULL,
 name_key TEXT NOT NULL UNIQUE,
 emoji TEXT NOT NULL,
 created_by INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles.achievement_grants (
 achievement_id INTEGER NOT NULL REFERENCES achievements(id),
 user_id INTEGER NOT NULL,
 actor_id INTEGER NOT NULL,
 granted_at INTEGER NOT NULL,
 PRIMARY KEY(achievement_id,user_id)
);
CREATE INDEX IF NOT EXISTS profiles.achievement_grants_by_user
 ON achievement_grants(user_id,granted_at);
CREATE TABLE IF NOT EXISTS profiles.kudos (
 user_id INTEGER NOT NULL,
 author_id INTEGER NOT NULL,
 day TEXT NOT NULL,
 message TEXT NOT NULL,
 created INTEGER NOT NULL,
 PRIMARY KEY(author_id,day)
);
CREATE INDEX IF NOT EXISTS profiles.kudos_by_user ON kudos(user_id,created);
CREATE TABLE IF NOT EXISTS profiles.public_cards (
 id INTEGER PRIMARY KEY,
 user_id INTEGER NOT NULL,
 snapshot TEXT NOT NULL,
 created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles.requests (
 id INTEGER PRIMARY KEY,
 requester INTEGER NOT NULL,
 owner INTEGER NOT NULL,
 channel_id INTEGER NOT NULL,
 expires INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending'
);
CREATE INDEX IF NOT EXISTS profiles.requests_waiting
 ON requests(requester,owner) WHERE state='pending';

PRAGMA profiles.user_version=1;
COMMIT;
"""


async def enqueue(conn, key, kind, subject, user=None, **data):
    await conn.execute(
        "INSERT OR IGNORE INTO profiles.jobs(key,kind,subject_id,user_id,data) VALUES(?,?,?,?,?)",
        (key, kind, subject, user, json.dumps(data, ensure_ascii=False)),
    )
