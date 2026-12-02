import asyncio

import pytest

from eventops.cloning import ClonePlan, apply_clone, preview_clone
from eventops.deliveries import enqueue_delivery
from eventops.domain import UserError
from eventops.task_reminders import save_schedule


async def test_repeated_clone_copies_the_tree_once(db, planner, eid):
    primary = await planner.add_task(eid, "Первая", 42, None, None, 42)
    root = await planner.add_task(eid, "Вторая", None, None, None, 42)
    await planner.add_task(eid, "Подзадача", 43, root, primary, 42)
    groups = tuple(await planner.event_group_ids(eid))
    plan = ClonePlan("event", eid, "Копия", groups=groups, children=True, dependencies=True)
    data = await preview_clone(db, plan)

    async def run():
        return await apply_clone(db, plan, 42, "clone:test", data["fingerprint"])

    first, second = await asyncio.gather(run(), run())
    assert first == second and first != eid
    copy = await planner.event(first)
    assert copy["state"] == "draft" and copy["discord_id"] is None and copy["starts"] is None
    a, b, c = await planner.tasks(first)
    assert (c["parent_id"], c["depends_on"]) == (b["id"], a["id"])
    assert all(t["state"] == "todo" and not t["owner_id"] for t in (a, b, c))


async def test_stale_assignment_and_cross_group_reminder_are_rejected(db, planner, eid):
    task = await planner.add_task(eid, "Работа", 43, None, None, 42)
    revision = (await planner.task(task))["revision"]
    await planner.change_task(task, 42, owner=44)
    with pytest.raises(UserError, match="изменилась"):
        await planner.change_task(task, 43, state="doing", assigned_only=True, expected=revision)
    with pytest.raises(UserError, match="недоступно"):
        await planner.change_task(task, 43, state="doing", assigned_only=True)
    with pytest.raises(UserError, match="группу этого события"):
        await save_schedule(
            db, 42, "group", task_id=task, group_id=(await planner.group("Ивент"))["id"]
        )
    assert (await planner.task(task))["reminder_mode"] == "off"


async def test_delivery_quota_and_duplicate_confirmation_are_atomic(db):
    targets = [("dm", i, {"source": "event", "id": 9}) for i in range(1, 51)]
    await asyncio.gather(*(enqueue_delivery(db, "first", 42, targets) for _ in range(3)))
    second = await asyncio.gather(
        enqueue_delivery(db, "second", 42, targets),
        enqueue_delivery(db, "third", 42, targets),
        return_exceptions=True,
    )
    assert sum(isinstance(x, UserError) for x in second) == 1
    assert (await db.one("SELECT count(*) AS n FROM deliveries"))["n"] == 100
