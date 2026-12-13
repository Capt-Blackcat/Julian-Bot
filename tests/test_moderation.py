import pytest

from eventops.attendance import replay
from eventops.domain import UserError
from eventops.moderation import active, change, public_history, queue_notice


async def test_cases_privacy_and_independent_restrictions(db):
    async def case(token, action="create", reason="Причина", **kw):
        return await change(db, 77, 42, token, action, reason, now=1000, **kw)

    watch = await case(1, kind="watch", days=1, note="secret")
    assert not active(await db.one("SELECT * FROM moderation_cases WHERE id=?", (watch,)), 87400)
    assert not await db.one("SELECT 1 FROM reputation")
    assert not await public_history(db, 77)
    with pytest.raises(UserError):
        await queue_notice(db, 77, watch, 1, 42)
    violation = await case(2, "convert", kind="violation", case_id=watch, expected=1, public=True)
    other = await case(3, kind="violation", reason="private")
    await case(4, kind="ban", case_id=violation, expected=2, days=2)
    await case(5, kind="points", case_id=violation, expected=2, amount=3, note="secret")
    await case(6, kind="ban", case_id=other, expected=3, days=1)
    async with db.transaction() as conn:
        state = await replay(conn, 77, 1000)
        assert state.score == 27 and state.strikes == 0 and state.blocked_until == 173800
    public = await public_history(db, 77)
    assert "Ограничение" in public and "secret" not in public and "private" not in public
    await case(7, "void", case_id=violation, expected=2, reason="ошибка")
    async with db.transaction() as conn:
        state = await replay(conn, 77, 1001)
        assert state.score == 50 and state.blocked_until == 87400
    assert not await public_history(db, 77)
    assert not await db.one("SELECT 1 FROM jobs WHERE kind='moderation_dm'")
    await queue_notice(db, 77, other, 3, 42)
    await queue_notice(db, 77, other, 3, 42)
    assert (await db.one("SELECT count(*) n FROM jobs WHERE kind='moderation_dm'"))["n"] == 1


async def test_timeline_groups_only_linked_case_entries(db):
    from eventops.moderation_ui import timeline_text, user_timeline
    from eventops.reputation import ledger_entry

    uid = 77
    await db.write("UPDATE instance SET moderation_channel=123 WHERE id=1")
    first = await change(db, uid, 42, 101, "create", "Причина", kind="violation",
                         category="Тип", reputation_rule="violation_1", now=1000)
    watch = await change(db, uid, 42, 102, "create", "Наблюдение", kind="watch", now=1000)
    second = await change(db, uid, 42, 103, "convert", "Причина", kind="violation",
                          case_id=watch, expected=102, reputation_rule="violation_1", now=1000)
    points = await change(db, uid, 42, 104, "create", "Баллы", kind="points",
                          case_id=first, expected=101, amount=3, now=1000)
    none = await change(db, uid, 42, 105, "create", "Без штрафа", kind="violation",
                        reputation_rule="none", now=1000)
    async with db.transaction() as conn:
        manual = await ledger_entry(
            conn, uid, 42, {"key": "balance", "name": "Баланс", "delta": 5},
            "Причина", 1000, source="manual:test", notify=False,
        )

    rows = await user_timeline(db, uid, 0, limit=20)
    assert len(rows) == 6
    cases = {r["event_id"]: r for r in rows if r["mod"]}
    assert cases[first]["delta"] == cases[second]["delta"] == -20
    assert cases[points]["delta"] == -3
    assert cases[watch]["delta"] == cases[none]["delta"] == 0
    assert all(r["rule_key"] is None for r in cases.values())
    assert [r["id"] for r in rows if not r["mod"]] == [manual]
    assert "-20" in timeline_text(cases[first])[0]
    assert "Тип" in timeline_text(cases[first])[1]
    assert await user_timeline(db, uid, 2, limit=2) == rows[2:4]

    await change(db, uid, 42, 106, "edit", "Уточнение", case_id=first,
                 expected=101, category="Новый тип", now=1001)
    await change(db, uid, 42, 107, "void", "Отмена", case_id=first, expected=106, now=1002)
    rows = await user_timeline(db, uid, 0, limit=20)
    assert len(rows) == 8
    original = next(r for r in rows if r["mod"] and r["event_id"] == first and r["delta"])
    assert original["voided_at"] == 1002
    assert "отменено" in timeline_text(original)[0]
    assert (await db.one("SELECT count(*) n FROM reputation_actions WHERE user_id=?", (uid,)))["n"] == 4


async def test_case_moderation_log_contains_penalty_once(db, monkeypatch):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from eventops import moderation
    from eventops.reputation import ledger_entry

    await db.write("UPDATE instance SET moderation_channel=123 WHERE id=1")
    case = await change(db, 77, 42, 201, "create", "Причина", kind="violation",
                        reputation_rule="violation_1", now=1000)
    jobs = await db.rows("SELECT * FROM jobs WHERE kind IN ('moderation_log','reputation_log')")
    assert len(jobs) == 1
    job = jobs[0]
    assert job["kind"] == "moderation_log"
    data = json.loads(job["data"])
    entry = await db.one("SELECT * FROM reputation_actions WHERE id=?", (data["entry_id"],))
    assert entry["source_key"] == f"case:{case}"
    channel = SimpleNamespace(id=123, send=AsyncMock())
    guild = SimpleNamespace(get_channel=lambda cid: channel)
    monkeypatch.setattr(moderation, "staff_channel", lambda guild, ch: True)
    assert await moderation.deliver(SimpleNamespace(db=db), guild, job, data) == "sent"
    channel.send.assert_awaited_once()
    content = channel.send.call_args.args[0]
    assert f"Нарушение #{case}" in content and "-20" in content and "Причина" in content

    async with db.transaction() as conn:
        await ledger_entry(conn, 77, 42, {"key": "balance", "name": "Баланс", "delta": 5},
                           "Ручная правка", 1001, source="manual:log", notify=False)
    assert (await db.one("SELECT count(*) n FROM jobs WHERE kind='reputation_log'"))["n"] == 1
