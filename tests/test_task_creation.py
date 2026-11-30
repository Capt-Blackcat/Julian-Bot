import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest
from discord.app_commands.namespace import ResolveKey

from eventops.ui import TaskView


@pytest.fixture
def task_ui(db, planner, eid):
    organizer = Mock(
        spec=discord.Member, id=42, roles=[SimpleNamespace(id=3)], bot=False, mention="<@42>"
    )
    assignee = Mock(spec=discord.Member, id=43, bot=False, mention="<@43>")
    channel = Mock(
        spec=discord.TextChannel,
        id=123,
        type=discord.ChannelType.text,
        mention="<#123>",
        send=AsyncMock(),
        permissions_for=Mock(
            return_value=discord.Permissions(view_channel=True, send_messages=True)
        ),
    )
    interaction = SimpleNamespace(
        guild_id=1,
        guild=SimpleNamespace(
            get_member={42: organizer, 43: assignee}.get,
            get_channel={123: channel}.get,
        ),
        user=organizer,
        message=object(),
        response=SimpleNamespace(
            defer=AsyncMock(),
            send_modal=AsyncMock(),
            send_message=AsyncMock(),
            is_done=lambda: False,
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    bot = SimpleNamespace(
        db=db,
        planner=planner,
        config=SimpleNamespace(guild_id=1, organizer_role_id=3, timezone=ZoneInfo("UTC")),
        dirty=False,
    )
    return TaskView(bot, organizer.id, eid), interaction, assignee, channel


async def open_form(view, interaction, button):
    await view.render()
    choice = next(item for item in view.children if getattr(item, "label", None) == button)
    await choice.callback(interaction)
    return interaction.response.send_modal.await_args.args[0]


async def submit(form, interaction, *, owner=None, deadline="", channel=None):
    fields = form.to_dict()["components"]
    selected = (
        {"value": "Проверить моды @everyone"},
        {"values": [str(owner.id)] if owner else []},
        {"value": deadline},
        {"values": [str(channel.id)] if channel else []},
    )
    components = [
        {
            "type": field["type"],
            "component": {
                "type": field["component"]["type"],
                "custom_id": field["component"]["custom_id"],
                **value,
            },
        }
        for field, value in zip(fields, selected, strict=True)
    ]
    resolved = {}
    if owner:
        resolved[ResolveKey(id=str(owner.id), type=6)] = owner
    if channel:
        resolved[ResolveKey(id=str(channel.id), type=7)] = discord.Object(channel.id)
    await form._scheduled_task(interaction, components, resolved)


async def test_create_task_with_settings_from_one_form(task_ui, planner, db, eid):
    view, interaction, assignee, channel = task_ui
    for index in range(6):
        await planner.add_task(eid, f"Existing {index}", 42, None, None, 42)
    form = await open_form(view, interaction, "Добавить задачу")
    fields = form.to_dict()["components"]
    assert [field["component"]["type"] for field in fields] == [4, 5, 4, 8]
    assert [field["component"].get("required", True) for field in fields] == [
        True,
        False,
        False,
        False,
    ]
    await submit(form, interaction, owner=assignee, deadline="20.4 19:00", channel=channel)

    task = (await planner.tasks(eid))[-1]
    assert task["owner_id"] == assignee.id
    due = datetime.fromtimestamp(task["deadline"], view.bot.config.timezone)
    assert (due.day, due.month, due.hour, due.minute) == (20, 4, 19, 0)
    entry = await db.one("SELECT * FROM audit ORDER BY id DESC LIMIT 1")
    assert entry["action"] == "task.create"
    assert entry["actor_id"] == interaction.user.id
    assert json.loads(entry["detail"])["deadline"] == task["deadline"]

    channel.send.assert_awaited_once()
    args, kwargs = channel.send.await_args
    assert f"{assignee.mention}, тебе задачка!" in args[0]
    assert "20.4 19:00" in args[0]
    assert kwargs["allowed_mentions"].to_dict() == {"users": [assignee.id], "parse": []}
    assert view.selected == task["id"] and view.page == 1
    interaction.edit_original_response.assert_awaited_once()
    assert "Пинг долетел" in interaction.followup.send.await_args.args[0]


async def test_new_subtask_defaults_to_author_without_ping(task_ui, planner, eid):
    view, interaction, _, channel = task_ui
    parent = await planner.add_task(eid, "Готовим сервер", 42, None, None, 42)
    form = await open_form(view, interaction, "Подзадача")
    await submit(form, interaction)
    task = (await planner.tasks(eid))[-1]
    assert task["parent_id"] == parent
    assert task["owner_id"] == interaction.user.id
    assert task["deadline"] is None
    channel.send.assert_not_awaited()


async def test_ping_failure_leaves_task_saved(task_ui, planner, eid):
    view, interaction, assignee, channel = task_ui
    channel.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
    )
    form = await open_form(view, interaction, "Добавить задачу")
    await submit(form, interaction, owner=assignee, channel=channel)

    tasks = await planner.tasks(eid)
    assert len(tasks) == 1 and tasks[0]["owner_id"] == assignee.id
    assert "Пинг не долетел" in interaction.followup.send.await_args.args[0]
    interaction.edit_original_response.assert_awaited_once()


@pytest.mark.parametrize("problem", ["deadline", "role"])
async def test_invalid_submission_does_not_save_or_ping(task_ui, planner, eid, problem):
    view, interaction, assignee, channel = task_ui
    form = await open_form(view, interaction, "Добавить задачу")
    if problem == "role":
        interaction.user.roles = []
    deadline = "20.4 25:00" if problem == "deadline" else ""
    await submit(form, interaction, owner=assignee, deadline=deadline, channel=channel)

    assert not await planner.tasks(eid)
    channel.send.assert_not_awaited()
    message = interaction.response.send_message.await_args.args[0]
    assert ("Дедлайн" if problem == "deadline" else "роли организатора") in message
