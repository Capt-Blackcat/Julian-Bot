import sqlite3
from contextlib import closing

import pytest

from eventops.db import SCHEMA, Database
from eventops.domain import Planner, UserError
from eventops.migrations import SCHEMA_VERSION
from eventops.recovery import apply_restore, search_changes


async def test_upgrade_foundation_preserves_records_and_backups(tmp_path):
    primary = tmp_path / "foundation.sqlite3"
    with closing(sqlite3.connect(primary)) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO instance(id,guild_id) VALUES(1,99)")
        conn.execute("INSERT INTO groups(id,name,name_key,side) VALUES(7,'Группа','группа','ADM')")
        conn.execute(
            "INSERT INTO events(id,title,description,open_end) VALUES(4,'Проверка','Текст',1)"
        )
        conn.execute("INSERT INTO event_groups VALUES(4,7)")
        conn.execute(
            "INSERT INTO tasks(id,event_id,title,state,problem) VALUES(8,4,'План','blocked','Ждём')"
        )
        conn.commit()
    backup = tmp_path / "backup.sqlite3"
    db = Database(primary, guild_id=99)
    await db.open()
    try:
        assert (await db.one("PRAGMA user_version"))["user_version"] == SCHEMA_VERSION
        task = await Planner(db).task(8)
        assert task["state"] == "todo" and task["problem"] == "Ждём"
        assert task["reminder_mode"] == "off"
        with closing(sqlite3.connect(backup)) as target:
            await db.conn.backup(target)
    finally:
        await db.close()
    copy = Database(backup, guild_id=99)
    await copy.open()
    try:
        assert not await copy.rows("PRAGMA foreign_key_check")
        assert (await copy.one("PRAGMA integrity_check"))["integrity_check"] == "ok"
        assert (await Planner(copy).event(4))["side"] == "ADM"
    finally:
        await copy.close()


async def test_undelete_preserves_refs_and_rejects_repeated_restore(db, planner, eid):
    task = await planner.add_task(eid, "До", None, None, None, 42)
    await planner.change_task(task, 42, title="После")
    (action,) = await search_changes(db, category="edit", kind="task", object_id=task)
    await apply_restore(db, action["id"], 42, "Восстановить название")
    assert (await planner.task(task))["title"] == "До"
    with pytest.raises(UserError, match="восстановлено"):
        await apply_restore(db, action["id"], 42, "Дубликат")
