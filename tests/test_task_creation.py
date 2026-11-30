import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest
from discord.app_commands.namespace import ResolveKey

from eventops.commands import install_commands
from eventops.domain import assignee_ids
from eventops.ui import AuditView, EventsView, TaskSettings, TaskView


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


async def submit_fields(form, interaction, selected, *, people=(), channel=None):
    fields = form.to_dict()["components"]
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
    resolved = {ResolveKey(id=str(user.id), type=6): user for user in people}
    if channel:
        resolved[ResolveKey(id=str(channel.id), type=7)] = discord.Object(channel.id)
    await form._scheduled_task(interaction, components, resolved)


async def submit(form, interaction, *, owners=(), deadline="", channel=None):
    selected = (
        {"value": "Проверить моды @everyone"},
        {"values": [str(user.id) for user in owners]},
        {"value": deadline},
        {"values": [str(channel.id)] if channel else []},
    )
    await submit_fields(form, interaction, selected, people=owners, channel=channel)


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
    owners = [interaction.user, assignee]
    await submit(form, interaction, owners=owners, deadline="20.4 19:00", channel=channel)

    task = (await planner.tasks(eid))[-1]
    assert assignee_ids(task) == [interaction.user.id, assignee.id]
    due = datetime.fromtimestamp(task["deadline"], view.bot.config.timezone)
    assert (due.day, due.month, due.hour, due.minute) == (20, 4, 19, 0)
    entry = await db.one("SELECT * FROM audit ORDER BY id DESC LIMIT 1")
    assert entry["action"] == "task.create"
    assert entry["actor_id"] == interaction.user.id
    assert json.loads(entry["detail"])["deadline"] == task["deadline"]

    channel.send.assert_awaited_once()
    args, kwargs = channel.send.await_args
    assert f"{interaction.user.mention} {assignee.mention}, вам задачка!" in args[0]
    assert "20.4 19:00" in args[0]
    assert kwargs["allowed_mentions"].to_dict() == {
        "users": [interaction.user.id, assignee.id],
        "parse": [],
    }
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
    await submit(form, interaction, owners=[assignee], channel=channel)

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
    await submit(form, interaction, owners=[assignee], deadline=deadline, channel=channel)

    assert not await planner.tasks(eid)
    channel.send.assert_not_awaited()
    message = interaction.response.send_message.await_args.args[0]
    assert ("Дедлайн" if problem == "deadline" else "роли организатора") in message


@pytest.mark.parametrize(
    "button, kind, filter_name",
    [
        ("Заметка", "note", "notes"),
        ("Проблема", "task.block", "problems"),
    ],
)
async def test_entry_is_saved_and_sent_only_with_selected_mentions(
    task_ui, planner, db, eid, button, kind, filter_name
):
    view, interaction, assignee, channel = task_ui
    task_id = await planner.add_task(eid, "Проверить мир", 42, None, None, 42)
    form = await open_form(view, interaction, button)
    text = "Проверить доступ @everyone"
    await submit_fields(
        form,
        interaction,
        [{"value": text}, {"values": [str(assignee.id)]}, {"values": [str(channel.id)]}],
        people=[assignee],
        channel=channel,
    )
    row = await db.one("SELECT * FROM audit WHERE action=? ORDER BY id DESC LIMIT 1", (kind,))
    assert row["actor_id"] == interaction.user.id
    assert json.loads(row["detail"])["tags"] == [assignee.id]
    args, kwargs = channel.send.await_args
    assert args == ("<@43>",)
    assert kwargs["allowed_mentions"].to_dict() == {"users": [43], "parse": []}
    assert "Проверить доступ" in kwargs["embed"].description
    assert kwargs["embed"].fields[0].value == "<@42>"
    if kind == "task.block":
        assert (await planner.task(task_id))["state"] == "blocked"
        assert f"Задача #{task_id}" in kwargs["embed"].description
        return_button = next(
            item for item in view.children if getattr(item, "label", None) == "Вернуть в очередь"
        )
        await return_button.callback(interaction)
        task = await planner.task(task_id)
        assert task["state"] == "todo" and not task["problem"]

    audit = AuditView(view.bot, interaction.user.id, eid)
    audit.filter = filter_name
    assert "Проверить доступ" in (await audit.render()).description


async def test_entry_can_stay_in_journal_or_be_sent_without_a_ping(task_ui, db):
    view, interaction, assignee, channel = task_ui
    form = await open_form(view, interaction, "Заметка")
    await submit_fields(
        form,
        interaction,
        [{"value": "Для журнала"}, {"values": ["43"]}, {"values": []}],
        people=[assignee],
    )
    channel.send.assert_not_awaited()
    assert json.loads((await db.one("SELECT detail FROM audit WHERE action='note'"))["detail"])[
        "tags"
    ] == [43]

    form = await open_form(view, interaction, "Заметка")
    await submit_fields(
        form,
        interaction,
        [{"value": "Для канала"}, {"values": []}, {"values": ["123"]}],
        channel=channel,
    )
    args, kwargs = channel.send.await_args
    assert args == (None,)
    assert kwargs["allowed_mentions"].to_dict() == {"users": [], "parse": []}


async def test_entry_remains_in_journal_when_discord_rejects_the_message(task_ui, db):
    view, interaction, assignee, channel = task_ui
    channel.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
    )
    form = await open_form(view, interaction, "Заметка")
    await submit_fields(
        form,
        interaction,
        [{"value": "Срочное"}, {"values": ["43"]}, {"values": ["123"]}],
        people=[assignee],
        channel=channel,
    )
    note = await db.one("SELECT detail FROM audit WHERE action='note'")
    assert json.loads(note["detail"])["text"] == "Срочное"
    assert "Сообщение не долетело" in interaction.followup.send.await_args.args[0]


async def test_update_task_assignees_with_picker(task_ui, planner, eid):
    view, interaction, assignee, _ = task_ui
    task_id = await planner.add_task(eid, "Проверить мир", 42, None, None, 42)
    settings = TaskSettings(view.bot, interaction.user.id, task_id)
    await settings.render()
    assert [item.id for item in settings.owner.default_values] == [42]
    settings.owner._handle_submit(
        interaction,
        {"values": ["42", "43"]},
        {ResolveKey(id="42", type=6): interaction.user, ResolveKey(id="43", type=6): assignee},
    )
    await settings.owner.callback(interaction)
    assert [item.id for item in settings.owner.default_values] == [42, 43]
    assert assignee_ids(await planner.task(task_id)) == [42, 43]


async def test_event_can_have_more_than_one_organizer(task_ui, planner, eid):
    view, interaction, assignee, _ = task_ui
    form = await open_form(view, interaction, "Кто ведёт событие?")
    await submit_fields(
        form,
        interaction,
        [{"values": ["42", "43"]}],
        people=[interaction.user, assignee],
    )
    assert assignee_ids(await planner.event(eid)) == [42, 43]
    assert "Ведут событие · <@42> <@43>" in (await view.render()).description


async def test_checklist_accepts_title_and_opens_an_event_picker_without_argument(task_ui):
    view, interaction, _, _ = task_ui
    client = discord.Client(intents=discord.Intents.none())
    bot = view.bot
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    command = bot.tree.get_command("чеклист")
    options = command.to_dict(bot.tree)["options"]
    assert options[0]["type"] == discord.AppCommandOptionType.string.value
    assert options[0]["autocomplete"] and not options[0]["required"]
    await command.callback(interaction, событие="тУРНИР")
    assert isinstance(interaction.followup.send.await_args.kwargs["view"], TaskView)
    await command.callback(interaction)
    assert isinstance(interaction.followup.send.await_args.kwargs["view"], EventsView)
    autocomplete = command._params["событие"].autocomplete
    assert [item.value for item in await autocomplete(interaction, "турнир")] == [
        f"#{view.event_id}"
    ]
    interaction.user.roles = []
    assert not await autocomplete(interaction, "")
    await client.close()
