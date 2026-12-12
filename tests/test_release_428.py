import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.deliveries import delivery_body
from eventops.domain import UserError
from eventops.meetings import complete_meeting
from eventops.purge import PurgeConfirmation, deletion_plan, process_native_purges


async def test_commander_purge_preserves_other_tasks_and_never_reuses_ids(db, planner, eid):
    parent = await planner.add_task(eid, "Родитель", None, None, None, 42)
    child = await planner.add_task(eid, "Подзадача", 43, parent, None, 42)
    linked = await planner.add_task(eid, "Зависимая", None, None, child, 42)
    await db.write("UPDATE instance SET setup_role_id=30")
    actor = Mock(spec=discord.Member, id=43, bot=False, roles=[SimpleNamespace(id=30)])
    native = SimpleNamespace(delete=AsyncMock())
    guild = SimpleNamespace(
        id=1,
        owner_id=42,
        unavailable=False,
        fetch_member=AsyncMock(return_value=actor),
        fetch_scheduled_event=AsyncMock(return_value=native),
    )
    bot = SimpleNamespace(
        db=db,
        config=SimpleNamespace(guild_id=1),
        roles=SimpleNamespace(lock=asyncio.Lock()),
        get_guild=lambda _: guild,
    )
    interaction = SimpleNamespace(
        guild=guild,
        guild_id=1,
        user=actor,
        response=AsyncMock(),
        edit_original_response=AsyncMock(),
    )

    async def open_purge(kind, pk):
        async with db.transaction() as conn:
            plan = await deletion_plan(conn, kind, pk)
        return PurgeConfirmation(bot, actor.id, kind, pk, plan)

    view = await open_purge("task", parent)
    actor.roles = []
    with pytest.raises(UserError, match="Куратор Julian"):
        await view.confirm.callback(interaction)
    assert await planner.task(child)
    actor.roles = [SimpleNamespace(id=30)]
    await view.confirm.callback(interaction)
    assert not await planner.task(child)
    assert (await planner.task(linked))["depends_on"] is None
    with pytest.raises(UserError, match="закрыто"):
        await view.confirm.callback(interaction)
    await db.write("UPDATE events SET discord_id=500 WHERE id=?", (eid,))
    await db.write("INSERT INTO event_closures(event_id,frozen_at) VALUES(?,1)", (eid,))
    await db.write(
        "INSERT INTO attendance(event_id,user_id,status,happened_at,actor_id) "
        "VALUES(?,43,'absent',1,42)",
        (eid,),
    )
    await (await open_purge("event", eid)).confirm.callback(interaction)
    assert not await planner.event(eid)
    assert not await db.rows("SELECT * FROM attendance")
    assert not await db.rows("PRAGMA foreign_key_check")
    assert await db.one("SELECT 1 FROM superseded_events WHERE discord_id=500")
    await process_native_purges(bot)
    await process_native_purges(bot)
    native.delete.assert_awaited_once()
    new_event = await planner.create_event(
        "Новая встреча", 100, 200, "Ивент", 42, 42, description="Тема"
    )
    assert new_event > eid
    assert await planner.add_task(new_event, "Новое", None, None, None, 42) > linked


async def test_meeting_minutes_are_committed_once_and_sent_to_current_participants(db, planner):
    await planner.add_group("Команда", "ADM", actor=42)
    eid = await planner.create_event("Встреча", None, None, "Команда", 43, 42, description="План")
    await planner.edit_event(eid, 42, roles=[30])
    event = await planner.event(eid)
    role = SimpleNamespace(id=30)
    lead = SimpleNamespace(id=42, roles=[], bot=False)
    direct = SimpleNamespace(id=43, roles=[], bot=False)
    by_role = SimpleNamespace(id=44, roles=[role], bot=False)
    role.members = [direct, by_role]
    people = {m.id: m for m in (lead, direct, by_role)}
    guild = SimpleNamespace(
        id=1, owner_id=42, get_role={30: role}.get, fetch_member=AsyncMock(side_effect=people.get)
    )
    bot = SimpleNamespace(
        db=db, planner=planner, config=SimpleNamespace(guild_id=1, organizer_role_id=None)
    )
    args = (bot, guild, eid, lead.id, event["meeting_revision"], "Приняли план @everyone")
    task = await planner.add_task(eid, "Список", None, None, None, 42)
    with pytest.raises(UserError, match="закрой"):
        await complete_meeting(*args)
    assert not await db.rows("SELECT * FROM deliveries")
    await planner.change_task(task, 42, state="completed")
    responses = await asyncio.gather(
        complete_meeting(*args), complete_meeting(*args), return_exceptions=True
    )
    assert responses.count(3) == 1
    assert sum(isinstance(response, UserError) for response in responses) == 1
    assert (await planner.event(eid))["state"] == "done"
    rows = await db.rows("SELECT * FROM deliveries ORDER BY target")
    assert [row["target"] for row in rows] == [42, 43, 44]
    assert all(json.loads(row["data"])["kind"] == "minutes" for row in rows)
    _, _, options = await delivery_body(bot, guild, rows[1])
    assert options["embed"].description == "Приняли план @everyone"
    assert options["allowed_mentions"].to_dict() == {"parse": []}
    by_role.roles.clear()
    assert await delivery_body(bot, guild, rows[2]) is None
