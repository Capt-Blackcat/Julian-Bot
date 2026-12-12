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
