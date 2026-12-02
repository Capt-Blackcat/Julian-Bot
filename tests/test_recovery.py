import asyncio

import pytest

from eventops.domain import UserError
from eventops.recovery import apply_restore, search_changes


async def test_concurrent_restore_is_single_and_preserves_task_tree(db, planner, eid):
    root = await planner.add_task(eid, "Первая", 42, None, None, 42)
    child = await planner.add_task(eid, "Подзадача", 43, root, None, 42)
    await planner.remove_task(root, 42)
    (row,) = await search_changes(db, category="delete", kind="task", object_id=root)
    results = await asyncio.gather(
        apply_restore(db, row["id"], 42, "Вернуть задачи"),
        apply_restore(db, row["id"], 42, "Повтор"),
        return_exceptions=True,
    )
    assert sum(isinstance(x, UserError) for x in results) == 1
    assert (await planner.task(child))["parent_id"] == root
    assert not await db.rows("PRAGMA foreign_key_check")


async def test_stale_and_expired_audit_undo_are_rejected(db, planner):
    group = await planner.add_group("Старая", "ADM", actor=42)
    group_id = group["id"]
    await planner.rename_group(group_id, "Новая", actor=42)
    (old,) = await search_changes(db, category="edit", kind="group", object_id=group_id)
    await planner.rename_group(group_id, "Позже", actor=42)
    with pytest.raises(UserError, match="изменился"):
        await apply_restore(db, old["id"], 42, "Откат")
    latest, *_ = await search_changes(db, category="edit", kind="group", object_id=group_id)
    await db.write("UPDATE changes SET created=unixepoch()-86400*40 WHERE id=?", (latest["id"],))
    with pytest.raises(UserError, match="истёк"):
        await apply_restore(db, latest["id"], 42, "Откат")
