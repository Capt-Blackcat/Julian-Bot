from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest

from eventops.domain import UserError, task_code
from eventops.live_tasks import refresh_panels, track_panel
from eventops.move_ui import Destinations
from eventops.recovery import apply_restore
from eventops.task_move import inspect_move, move_task
from eventops.ui import TaskSettings, matching_events
from eventops.workspace import MyWorkspace


async def test_project_transfer_and_restore(db, planner, eid):
    bot = SimpleNamespace(db=db, planner=planner, config=SimpleNamespace(timezone=ZoneInfo("UTC")))
    await db.write("UPDATE instance SET journal_channel=123")
    first = await planner.add_group("Бюро", "ADM", actor=42)
    second = await planner.add_group("Другая", "ADM", actor=42)

    async def project(title, group):
        return await planner.create_event(
            title, None, None, group["name"], 42, 42, project=True, description=title
        )

    a = await project("План А", first)
    b = await project("План Б", second)
    dep = await planner.add_task(a, "Блокер", 43, None, None, 42)
    parent = await planner.add_task(a, "Родитель", 43, None, None, 42)
    task = await planner.add_task(
        a, "Текст", 42, parent, dep, 43, deadline=123, description="Подробности"
    )
    sub = await planner.add_task(a, "Дочерняя", 43, task, None, 42)
    await planner.note(a, 42, "Заметка", task_id=sub)
    canceled = await planner.add_task(a, "Отменённая", 42, None, None, 43)
    await planner.change_task(canceled, 42, state="canceled")
    workspace = MyWorkspace(bot, 42, admin=True)
    mine = str((await workspace.render()).to_dict())
    assert "Текст" in mine and "Отменённая" not in mine and "План А" not in mine
    workspace.section = "project"
    assert "План А" in str((await workspace.render()).to_dict())
    card = TaskSettings(bot, 42, task)
    await card.render()
    assert card.move in card.children
    for q in (str(b), task_code(await planner.event(b)), "план б"):
        assert [x[0] for x in await Destinations(card, query=q).choices()] == [b]
    assert len(await matching_events(bot, "план", kind="project")) == 2

    async def plan(dest):
        async with db.transaction() as conn:
            return await inspect_move(conn, task, dest)

    with pytest.raises(UserError):
        await plan(eid)
    pending = await plan(b)
    workspace.section = "task"
    bot.config.guild_id = 1
    bot.config.organizer_role_id = 99
    member = SimpleNamespace(bot=False, id=42, roles=[SimpleNamespace(id=99)])
    guild = SimpleNamespace(id=1, fetch_member=AsyncMock(return_value=member))
    bot.get_guild = lambda _: guild
    msg = Mock(spec=discord.WebhookMessage, id=123, edit=AsyncMock())
    track_panel(workspace, msg)
    await move_task(db, pending, 42)
    await refresh_panels(bot, {a, b})
    assert "ДРУ" in str(msg.edit.await_args.kwargs["embed"].to_dict())
    member.roles = []
    await refresh_panels(bot, {a, b})
    msg.edit.assert_awaited_once()
    with pytest.raises(UserError):
        await move_task(db, pending, 42)
    moved = await planner.task(task)
    assert (moved["group_no"], moved["parent_id"], moved["depends_on"]) == (second["id"], None, dep)
    assert (moved["deadline"], moved["description"], moved["assignees"]) == (
        123,
        "Подробности",
        "42",
    )
    assert (await planner.task(sub))["event_id"] == b
    assert (await db.one("SELECT event_id FROM audit WHERE task_id=?", (sub,)))["event_id"] == b
    action = (await db.one("SELECT undo_id FROM journal_outbox WHERE operation='task.move'"))[
        "undo_id"
    ]
    await apply_restore(db, action, 42, "Ошибочно")
    assert (await planner.task(task))["parent_id"] == parent
    assert (await planner.task(sub))["event_id"] == a
    with pytest.raises(UserError):
        await apply_restore(db, action, 42, "Повтор")
    await move_task(db, await plan(-first["id"]), 42)
    assert "Без проекта" in (await card.render()).description
    assert len(await matching_events(bot, "", kind="project")) == 2
    stale = await plan(b)
    await planner.change_task(task, 42, description="Новое")
    with pytest.raises(UserError):
        await move_task(db, stale, 42)
    assert (await planner.task(task))["event_id"] == -first["id"]
    await move_task(db, await plan(b), 42)
    assert (await planner.task(task))["description"] == "Новое"
    await planner.change_task(sub, 42, description="Новое")
    latest = await db.one("SELECT max(id) AS id FROM changes WHERE operation='task.move'")
    with pytest.raises(UserError):
        await apply_restore(db, latest["id"], 42, "После правок")
    assert not await db.rows("PRAGMA foreign_key_check")
