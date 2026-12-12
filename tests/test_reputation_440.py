from zoneinfo import ZoneInfo

from eventops.attendance import DAY, Attendance
from eventops.moderation import change
from eventops.reputation import event_access, set_admission


async def test_score_cap_refusal_and_distinctions_survive_replay(db, planner):
    from eventops.reputation import apply_rule_in, decline

    attendance = Attendance(db)
    await db.write("UPDATE reputation_policy SET migrated_at=0")
    tz = ZoneInfo("UTC")
    uid = 88
    for i in range(5):
        await attendance.manual_mark(
            uid, 42, "present", f"Встреча {i}", 1800 + i, tz, now=(1 + i) * DAY
        )
    assert (await attendance.reputation(uid, now=5 * DAY))["score"] == 79
    await attendance.manual_mark(uid, 42, "present", "Другое окно", 1900, tz, now=8 * DAY)
    assert (await attendance.reputation(uid, now=8 * DAY))["score"] == 82
    event = await planner.create_event(
        "Матч", 10 * DAY, None, "Ивент", 42, 42, description="Тест политики"
    )
    async with db.transaction() as conn:
        for _ in range(2):
            await decline(conn, event, uid, 10 * DAY, 10 * DAY - 60)
    assert (await attendance.reputation(uid, now=10 * DAY))["score"] == 79
    await planner.edit_event(event, 42, state="done")
    await attendance.close(event, None, 42, {uid}, set(), now=10 * DAY)
    async with db.transaction() as conn:
        for _ in range(2):
            await apply_rule_in(
                conn, [uid], 42, "distinction_2", "distinction", "Ведущий", 10 * DAY, event_id=event
            )
    score = (await attendance.reputation(uid, now=10 * DAY))["score"]
    assert score == 95
    awards = await db.rows(
        "SELECT rule_key,voided_at FROM reputation_actions WHERE event_id=?", (event,)
    )
    assert sum(row["rule_key"] == "distinction_2" for row in awards) == 1
    assert next(row for row in awards if row["rule_key"] == "late")["voided_at"] == 10 * DAY


async def test_way_back_pauses_and_admission_never_bypasses_sanction(db, planner):
    attendance = Attendance(db)
    await db.write("UPDATE reputation_policy SET migrated_at=0")
    uid = 91
    case = await change(
        db,
        uid,
        42,
        2001,
        "create",
        "Причина",
        kind="violation",
        reputation_rule="violation_3",
        now=DAY,
    )
    event = await planner.create_event(
        "Матч", 30 * DAY, None, "Ивент", 42, 42, description="Тест политики"
    )
    assert await event_access(db, uid, event, now=DAY) == "approval"
    await set_admission(db, event, uid, 42, True)
    assert await event_access(db, uid, event, now=DAY) == "open"
    await change(
        db,
        uid,
        42,
        2002,
        "create",
        "Ограничение",
        kind="ban",
        case_id=case,
        expected=2001,
        days=3,
        now=2 * DAY,
    )
    assert await event_access(db, uid, event, now=3 * DAY) == "sanction"
    assert (await attendance.reputation(uid, now=6 * DAY))["recovery_at"] == 11 * DAY
    await attendance.refresh_expired(10 * DAY)
    assert (await attendance.reputation(uid, now=10 * DAY))["score"] == 20
    await attendance.refresh_expired(11 * DAY)
    await attendance.refresh_expired(11 * DAY)
    assert (await attendance.reputation(uid, now=11 * DAY))["score"] == 22
    assert len(await db.rows("SELECT id FROM reputation_actions WHERE rule_key='recovery'")) == 1


async def test_upgrade_preserves_ledger_watch_and_active_manual_restriction(tmp_path, monkeypatch):
    from eventops.db import Database
    from eventops.migrations import MIGRATIONS

    db = Database(tmp_path / "previous.sqlite3", guild_id=1)
    with monkeypatch.context() as patch:
        patch.delitem(MIGRATIONS, 40400)
        patch.delitem(MIGRATIONS, 40401)
        for version in list(MIGRATIONS):
            if version >= 40500:
                patch.delitem(MIGRATIONS, version)
        await db.open()
        await db.write(
            "INSERT INTO reputation(user_id,score,strikes,blocked_until) "
            "VALUES(88,-4,0,unixepoch()+86400)"
        )
        await db.write(
            "INSERT INTO reputation_actions"
            "(user_id,actor_id,action,reason,created,delta) "
            "VALUES(88,42,'balance','До миграции',unixepoch(),-4)"
        )
        await db.write(
            "INSERT INTO moderation_cases(user_id,actor_id,kind,reason,created,revision) "
            "VALUES(88,42,'watch','Старая отметка',unixepoch(),1)"
        )
        await db.close()
    await db.open()
    try:
        state = await Attendance(db).reputation(88)
        assert state["score"] == 66 and state["blocked_until"]
        assert await db.one("SELECT 1 FROM moderation_cases WHERE kind='watch' AND closed IS NULL")
        assert await db.one("SELECT 1 FROM reputation_actions WHERE reason='До миграции'")
        assert not await db.rows("PRAGMA foreign_key_check")
    finally:
        await db.close()


async def test_rules_snapshot_and_admin_revocation(db):
    from eventops.reputation import apply_rule_in, void_entry

    uid = 83
    attendance = Attendance(db)
    async with db.transaction() as conn:
        assert (
            await apply_rule_in(
                conn,
                [uid, uid],
                42,
                "community_1",
                "community",
                "Первый вклад",
                100,
                source="grant:1",
            )
            == 1
        )
        await conn.execute(
            "INSERT INTO reputation_rules(key,name,trigger,delta) "
            "VALUES('community_1','Новый вклад','community',8)"
        )
        assert (
            await apply_rule_in(
                conn, [uid], 42, "community_1", "community", "Повтор запроса", 100, source="grant:1"
            )
            == 0
        )
        assert (
            await apply_rule_in(
                conn, [uid], 42, "community_1", "community", "Еще вклад", 101, source="grant:2"
            )
            == 1
        )
    assert (await attendance.reputation(uid))["score"] == 83
    original = await db.one(
        "SELECT id,rule_name,delta FROM reputation_actions WHERE source_key='grant:1'"
    )
    assert original["delta"] == 5 and original["rule_name"] == "Вклад в сообщество I"
    await void_entry(db, uid, original["id"], 42, "Ошибочное начисление")
    assert (await attendance.reputation(uid))["score"] == 78
