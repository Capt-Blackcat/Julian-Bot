import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from eventops.domain import UserError, date_range, parse_time

TZ = ZoneInfo("Europe/Moscow")


async def test_overlap_includes_multiday_and_excludes_touching_end(planner, eid):
    rows = await planner.list_events(1_800_005_000, 1_800_020_000, private=False)
    assert rows[0]["id"] == eid
    assert not await planner.list_events(1_800_010_000, 1_800_020_000, private=False)


async def test_public_excludes_drafts_closed_and_archived(planner, eid):
    for state in ("draft", "done", "canceled"):
        await planner.edit_event(eid, 42, state=state)
        assert not await planner.list_events(0, 2_000_000_000, private=False)
        assert await planner.list_events(0, 2_000_000_000, private=True)
    await planner.archive_event(eid, 42)
    assert not await planner.list_events(0, 2_000_000_000, private=True)


async def test_group_is_private_filter(planner, eid):
    assert not await planner.list_events(0, 2_000_000_000, private=True, group="Other")
    assert await planner.list_events(0, 2_000_000_000, private=False, group="Other")


@pytest.mark.parametrize("title", ["", " ", "x" * 121])
async def test_event_name_validation(planner, title):
    with pytest.raises(UserError):
        await planner.create_event(title, 1, 2, "Ивент", 1, 1, description="Описание")


async def test_dates_and_invalid_edit_rollback(planner, eid, db):
    with pytest.raises(UserError):
        await planner.edit_event(eid, 42, ends=1)
    assert (await db.one("SELECT ends FROM events WHERE id=?", (eid,)))["ends"] == 1_800_010_000
    assert len(await db.rows("SELECT id FROM journal_outbox WHERE object_type='event'")) == 1


async def test_tasks_readiness_and_automatic_reopen(planner, eid, db):
    tid = await planner.add_task(eid, "Check server", 12, None, None, 42)
    with pytest.raises(UserError):
        await planner.edit_event(eid, 42, state="ready")
    await planner.change_task(tid, 12, state="done")
    await planner.edit_event(eid, 42, state="ready")
    await planner.change_task(tid, 12, state="todo")
    assert (await db.one("SELECT state FROM events WHERE id=?", (eid,)))["state"] == "planning"
    await planner.change_task(tid, 12, state="done")
    await planner.edit_event(eid, 42, state="ready")
    await planner.add_task(eid, "New work", None, None, None, 42)
    assert (await db.one("SELECT state FROM events WHERE id=?", (eid,)))["state"] == "planning"


async def test_parent_cannot_finish_with_open_descendant(planner, eid):
    root = await planner.add_task(eid, "Root", None, None, None, 42)
    child = await planner.add_task(eid, "Child", None, root, None, 42)
    with pytest.raises(UserError, match="подзадачу"):
        await planner.change_task(root, 42, state="done")
    await planner.change_task(child, 42, state="done")
    await planner.change_task(root, 42, state="done")
    with pytest.raises(UserError, match="родительскую"):
        await planner.change_task(child, 42, state="todo")


async def test_prerequisite_blocks_start_finish_and_reopen(planner, eid):
    first = await planner.add_task(eid, "First", None, None, None, 42)
    later = await planner.add_task(eid, "Later", None, None, first, 42)
    for state in ("doing", "done"):
        with pytest.raises(UserError, match="зависимость"):
            await planner.change_task(later, 42, state=state)
    await planner.change_task(first, 42, state="done")
    await planner.change_task(later, 42, state="doing")
    with pytest.raises(UserError, match="зависимую"):
        await planner.change_task(first, 42, state="todo")
    await planner.change_task(later, 42, state="todo")
    await planner.change_task(first, 42, state="todo")


async def test_combined_parent_dependency_cycle_is_rejected(planner, eid):
    a = await planner.add_task(eid, "A", None, None, None, 42)
    b = await planner.add_task(eid, "B depends A", None, None, a, 42)
    with pytest.raises(UserError, match="цикл"):
        await planner.add_task(eid, "A child depends B", None, a, b, 42)
    assert len(await planner.tasks(eid)) == 2


async def test_subtask_cannot_depend_on_parent(planner, eid):
    a = await planner.add_task(eid, "A", None, None, None, 42)
    with pytest.raises(UserError):
        await planner.add_task(eid, "Child", None, a, a, 42)


async def test_cross_event_parent_and_dependency_rejected(planner, eid):
    other = await planner.create_event("Other", 1, 2, "Ивент", None, 42, description="Описание")
    tid = await planner.add_task(other, "Other task", None, None, None, 42)
    for parent, dependency in [(tid, None), (None, tid)]:
        with pytest.raises(UserError):
            await planner.add_task(eid, "Wrong", None, parent, dependency, 42)


async def test_depth_limit(planner, eid):
    branch = await planner.add_task(eid, "Branch", None, None, None, 42)
    ancestor = await planner.add_task(eid, "Ancestor", None, None, None, 42)
    parent = None
    for n in range(4):
        parent = await planner.add_task(eid, f"Level {n}", None, parent, None, 42)
    with pytest.raises(UserError):
        await planner.add_task(eid, "Too deep", None, parent, None, 42)
    await planner.change_task(ancestor, 42, parent=branch)
    with pytest.raises(UserError, match="уровня"):
        await planner.change_task(branch, 42, parent=parent)
    assert (await planner.task(branch))["parent_id"] is None


async def test_blocked_requires_reason_and_audits_actor(planner, eid, db):
    tid = await planner.add_task(eid, "Work", 1, None, None, 42)
    with pytest.raises(UserError):
        await planner.change_task(tid, 99, state="blocked")
    await planner.change_task(tid, 99, state="blocked", problem="Нет доступа к серверу")
    await planner.change_task(tid, 99, owner=55)
    rows = await db.rows("SELECT * FROM journal_outbox ORDER BY id")
    assert rows[-1]["actor_id"] == 99
    assert rows[-1]["object_id"] == tid and "assignees" in rows[-1]["fields"]
    assert (await planner.tasks(eid))[0]["problem"] == "Нет доступа к серверу"


async def test_subtree_archive_preserves_history_and_dependency_guard(planner, eid, db):
    root = await planner.add_task(eid, "Root", None, None, None, 42)
    child = await planner.add_task(eid, "Child", None, root, None, 42)
    dependent = await planner.add_task(eid, "Depends", None, None, child, 42)
    with pytest.raises(UserError):
        await planner.remove_task(root, 42)
    await planner.remove_task(dependent, 42)
    await planner.remove_task(root, 42)
    assert not await planner.tasks(eid)
    assert len(await db.rows("SELECT * FROM tasks")) == 3
    assert (
        len(await db.rows("SELECT id FROM journal_outbox WHERE object_type IN ('task','event')"))
        == 6
    )


async def test_notes_survive_event_archive(planner, eid, db):
    await planner.note(eid, 123, "Нужен ведущий")
    await planner.archive_event(eid, 42)
    entry = await db.one("SELECT * FROM audit WHERE action='note'")
    assert entry["actor_id"] == 123
    assert json.loads(entry["detail"])["text"] == "Нужен ведущий"
    with pytest.raises(UserError):
        await planner.add_task(eid, "Hidden", None, None, None, 42)


async def test_concurrent_mutations_are_atomic(planner, eid, db):
    await asyncio.gather(*(planner.note(eid, n, f"Note {n}") for n in range(30)))
    assert len(await db.rows("SELECT * FROM audit WHERE action='note'")) == 30


async def test_native_import_deduplicates_preserves_group_and_archive(planner, db):
    native = dict(id=900, title="Native", starts=100, ends=200, status="scheduled")
    event = await planner.sync_native(native)
    group = await planner.add_group("Game night", "MEM", actor=42)
    await planner.change_event_groups(event, 42, add=(group["id"],))
    await planner.archive_event(event, 42)
    await planner.sync_native(native | {"title": "Renamed", "status": "active"})
    row = await db.one("SELECT * FROM events WHERE id=?", (event,))
    assert row["archived"] == 1
    assert group["id"] in await planner.event_group_ids(event)
    assert row["title"] == "Renamed" and row["state"] == "live"
    assert len(await db.rows("SELECT * FROM events")) == 1


async def test_native_dates_must_be_edited_in_discord(planner):
    event = await planner.sync_native(
        dict(id=900, title="Native", starts=100, ends=200, status="scheduled")
    )
    with pytest.raises(UserError, match="Discord"):
        await planner.edit_event(event, 42, title="Other")


def test_local_time_and_inclusive_date_end():
    a = parse_time("2026-11-28 19:00", TZ)
    assert datetime.fromtimestamp(a, TZ).hour == 19
    start, end = date_range("2026-11-28", "2026-11-28", TZ)
    assert end - start == 86400


@pytest.mark.parametrize("value", ["bad", "2026-02-30"])
def test_invalid_date(value):
    with pytest.raises(UserError):
        parse_time(value, TZ)


@pytest.mark.parametrize("value", ["2026-03-29 02:30", "2026-10-25 02:30"])
def test_dst_ambiguity_and_nonexistent_time_rejected(value):
    with pytest.raises(UserError):
        parse_time(value, ZoneInfo("Europe/Berlin"))


def test_explicit_offset_resolves_dst():
    assert parse_time("2026-10-25T02:30:00+02:00", ZoneInfo("Europe/Berlin"))


def test_range_start_without_end_is_30_days():
    a, b = date_range("2030-01-01", None, TZ)
    assert b - a == 30 * 86400


async def test_native_readiness_survives_reimport_and_reopens_with_new_task(planner, db):
    native = dict(id=900, title="Native", starts=100, ends=200, status="scheduled")
    eid = await planner.sync_native(native)
    await planner.edit_event(eid, 42, state="ready")
    await planner.sync_native(native)
    assert (await db.one("SELECT state FROM events WHERE id=?", (eid,)))["state"] == "ready"
    await planner.add_task(eid, "More prep", 42, None, None, 42)
    assert (await db.one("SELECT state FROM events WHERE id=?", (eid,)))["state"] == "planning"


async def test_native_postevent_tasks_remain_editable(planner):
    eid = await planner.sync_native(
        dict(id=900, title="Native", starts=100, ends=200, status="completed")
    )
    tid = await planner.add_task(eid, "Postmortem", 42, None, None, 42)
    await planner.change_task(tid, 42, state="done")
    assert (await planner.tasks(eid))[0]["state"] == "done"
