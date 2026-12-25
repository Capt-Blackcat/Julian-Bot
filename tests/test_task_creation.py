import json
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest
from discord.app_commands.namespace import ResolveKey

from eventops.commands import AssignedView, install_commands
from eventops.domain import UserError, assignee_ids
from eventops.notifications import Notifier
from eventops.roles import RoleSync
from eventops.ui import (
    AuditView,
    EventActions,
    EventsView,
    GroupsView,
    MonthView,
    TaskSettings,
    TaskView,
)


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
        id=9100,
        guild_id=1,
        guild=SimpleNamespace(
            id=1,
            owner_id=99,
            unavailable=False,
            me=object(),
            get_member={42: organizer, 43: assignee}.get,
            get_channel={123: channel}.get,
            get_role=lambda _: None,
        ),
        user=organizer,
        message=object(),
        response=SimpleNamespace(
            defer=AsyncMock(),
            send_modal=AsyncMock(),
            send_message=AsyncMock(),
            edit_message=AsyncMock(),
            is_done=lambda: False,
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    bot = SimpleNamespace(
        db=db,
        planner=planner,
        config=SimpleNamespace(
            guild_id=1, organizer_role_id=3, event_role_id=5, timezone=ZoneInfo("UTC")
        ),
        get_guild=lambda _: interaction.guild,
    )
    bot.roles = RoleSync(bot)
    bot.notifier = Notifier(bot)
    return TaskView(bot, organizer.id, eid), interaction, assignee, channel


async def click_button(view, interaction, label):
    await view.render()
    if not any(getattr(item, "label", None) == label for item in view.children):
        if isinstance(view, TaskView) and label in (
            "Редактировать событие",
            "Дедлайн события",
            "Группы",
        ):
            await click_button(view, interaction, "Действия события")
            view = interaction.edit_original_response.await_args.kwargs["view"]
        elif (
            isinstance(view, TaskSettings)
            and label
            in {
                view.manual_notice.label,
                view.notify.label,
                view.problems.label,
                view.reminders.label,
            }
            and not view.communication
        ):
            await click_button(view, interaction, "Уведомления и заметки")
    choice = next(item for item in view.children if getattr(item, "label", None) == label)
    await choice.callback(interaction)


async def set_task_stage(view, interaction, state):
    await view.render()
    menu = next(
        item
        for item in view.children
        if (getattr(item, "placeholder", None) or "").startswith("Статус задачи")
    )
    menu._handle_submit(interaction, {"values": [state]}, {})
    await menu.callback(interaction)


async def open_form(view, interaction, button):
    if button == "Проблема":
        await set_task_stage(view, interaction, "blocked")
    else:
        await click_button(view, interaction, button)
    return interaction.response.send_modal.await_args.args[0]


async def choose_values(view, interaction, *values):
    menu = next(item for item in view.children if isinstance(item, discord.ui.Select))
    menu._handle_submit(interaction, {"values": list(map(str, values))}, {})
    await menu.callback(interaction)


async def submit_fields(form, interaction, selected, *, people=(), channel=None, role=None):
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
    if role:
        resolved[ResolveKey(id=str(role.id), type=8)] = role
    await form._scheduled_task(interaction, components, resolved)


async def submit(form, interaction, *, owners=(), deadline="", channel=None):
    selected = (
        {"value": "Проверить моды @everyone"},
        {"value": "Подготовить сервер\nПроверить вход"},
        {"values": [str(user.id) for user in owners]},
        {"value": deadline},
        {"values": [str(channel.id)] if channel else []},
    )
    await submit_fields(form, interaction, selected, people=owners, channel=channel)


async def test_create_task_with_settings_from_one_form(task_ui, planner, db, eid):
    view, interaction, assignee, channel = task_ui
    for index in range(6):
        await planner.add_task(eid, f"Existing {index}", 42, None, None, 42)
    form = await open_form(view, interaction, "Задача")
    fields = form.to_dict()["components"]
    assert [field["component"]["type"] for field in fields] == [
        4,
        4,
        discord.ComponentType.mentionable_select.value,
        4,
        8,
    ]
    assert [field["component"].get("required", True) for field in fields] == [
        True,
        False,
        False,
        False,
        False,
    ]
    owners = [interaction.user, assignee]
    await submit(form, interaction, owners=owners, deadline="20.4 19:00", channel=channel)

    task = (await planner.tasks(eid))[-1]
    assert task["description"] == "Подготовить сервер\nПроверить вход"
    assert assignee_ids(task) == [interaction.user.id, assignee.id]
    due = datetime.fromtimestamp(task["deadline"], view.bot.config.timezone)
    assert (due.day, due.month, due.hour, due.minute) == (20, 4, 19, 0)
    entry = await db.one(
        "SELECT * FROM journal_outbox WHERE operation='task.create' ORDER BY id DESC LIMIT 1"
    )
    assert entry["operation"] == "task.create"
    assert entry["actor_id"] == interaction.user.id
    assert "deadline" in entry["fields"] and entry["object_id"] == task["id"]

    channel.send.assert_awaited_once()
    args, kwargs = channel.send.await_args
    assert f"{interaction.user.mention} {assignee.mention}, вам задачка!" in args[0]
    assert f"**Кто назначил** · {interaction.user.mention}" in args[0]
    assert "20.4 19:00" in args[0]
    assert kwargs["allowed_mentions"].to_dict() == {
        "users": [interaction.user.id, assignee.id],
        "parse": [],
    }
    assert view.selected == task["id"] and view.page == 1
    interaction.edit_original_response.assert_awaited_once()
    assert "Сообщение отправлено" in interaction.followup.send.await_args.args[0]


async def test_assignment_shows_each_organizer_in_task_and_assignee_list(task_ui, planner, eid):
    view, interaction, assignee, channel = task_ui
    task_id = await planner.add_task(eid, "Проверить мир", assignee.id, None, None, 44)
    await planner.change_task(task_id, 45, owner=[assignee.id, interaction.user.id])
    await planner.change_task(task_id, 46, title="Проверить вход", owner=[42, 43])

    task_card = TaskSettings(view.bot, interaction.user.id, task_id)
    description = (await task_card.render()).description
    assert "<@44> → <@43>" in description
    assert "<@45> → <@42>" in description
    assert "<@46>" not in description
    listing = await AssignedView(view.bot, interaction.user.id, assignee.id).render()
    assert "Кто назначил · <@44>" in listing.fields[0].value

    await planner.change_task(task_id, 47, owner=[assignee.id])
    task_card.channel_id = channel.id
    await click_button(task_card, interaction, "Отправить с тегом")
    content = channel.send.await_args.args[0]
    assert "**Кто назначил** · <@44>" in content
    assert "<@45>" not in content
    assert channel.send.await_args.kwargs["allowed_mentions"].to_dict()["users"] == [43]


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
    form = await open_form(view, interaction, "Задача")
    await submit(form, interaction, owners=[assignee], channel=channel)

    tasks = await planner.tasks(eid)
    assert len(tasks) == 1 and tasks[0]["owner_id"] == assignee.id
    assert "Не удалось отправить уведомление" in interaction.followup.send.await_args.args[0]
    interaction.edit_original_response.assert_awaited_once()


@pytest.mark.parametrize("problem", ["deadline", "role"])
async def test_invalid_submission_does_not_save_or_ping(task_ui, planner, eid, problem):
    view, interaction, assignee, channel = task_ui
    form = await open_form(view, interaction, "Задача")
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
        ("Проблема", "task.block", "problems"),
    ],
)
async def test_entry_is_saved_and_sent_only_with_selected_mentions(
    task_ui, planner, db, eid, button, kind, filter_name
):
    view, interaction, assignee, channel = task_ui
    task_id = await planner.add_task(eid, "Проверить мир", 42, None, None, 42)
    form_view = EventActions(view) if kind == "note" else view
    form = await open_form(form_view, interaction, button)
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
        assert (await planner.task(task_id))["problem"]
        assert f"Задача #{task_id}" in kwargs["embed"].description
        await set_task_stage(view, interaction, "todo")
        task = await planner.task(task_id)
        assert task["state"] == "todo" and not task["problem"]

    audit = AuditView(view.bot, interaction.user.id, eid)
    audit.filter = filter_name
    assert "Проверить доступ" in (await audit.render()).description


async def test_entry_can_stay_in_journal_or_be_sent_without_a_ping(task_ui, db, planner, eid):
    view, interaction, assignee, channel = task_ui
    await planner.add_task(eid, "Задача", 42, None, None, 42)
    form = await open_form(view, interaction, "Проблема")
    await submit_fields(
        form,
        interaction,
        [{"value": "Для журнала"}, {"values": ["43"]}, {"values": []}],
        people=[assignee],
    )
    channel.send.assert_not_awaited()
    assert json.loads(
        (await db.one("SELECT detail FROM audit WHERE action='task.block'"))["detail"]
    )["tags"] == [43]

    form = await open_form(view, interaction, "Проблема")
    await submit_fields(
        form,
        interaction,
        [{"value": "Для канала"}, {"values": []}, {"values": ["123"]}],
        channel=channel,
    )
    args, kwargs = channel.send.await_args
    assert args == (None,)
    assert kwargs["allowed_mentions"].to_dict() == {"users": [], "parse": []}


async def test_entry_remains_in_journal_when_discord_rejects_the_message(task_ui, db, planner, eid):
    view, interaction, assignee, channel = task_ui
    await planner.add_task(eid, "Задача", 42, None, None, 42)
    channel.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
    )
    form = await open_form(view, interaction, "Проблема")
    await submit_fields(
        form,
        interaction,
        [{"value": "Срочное"}, {"values": ["43"]}, {"values": ["123"]}],
        people=[assignee],
        channel=channel,
    )
    note = await db.one("SELECT detail FROM audit WHERE action='task.block'")
    assert json.loads(note["detail"])["text"] == "Срочное"
    assert "Сообщение не долетело" in interaction.followup.send.await_args.args[0]


async def test_edit_task_from_event_in_prefilled_form(task_ui, planner, eid):
    view, interaction, assignee, channel = task_ui
    year = datetime.now(ZoneInfo("UTC")).year
    task_id = await planner.add_task(
        eid,
        "Проверить мир",
        42,
        None,
        None,
        42,
        description="Черновик",
        deadline=int(datetime(year, 1, 15, 8, tzinfo=ZoneInfo("UTC")).timestamp()),
    )
    await click_button(view, interaction, "Открыть")
    settings = interaction.edit_original_response.await_args.kwargs["view"]
    assert isinstance(settings, TaskSettings)
    assert settings.task_id == task_id
    form = await open_form(settings, interaction, "Поля задачи")
    fields = [item["component"] for item in form.to_dict()["components"]]
    assert fields[0]["value"] == "Проверить мир"
    assert fields[1]["value"] == "Черновик"
    assert fields[2]["default_values"] == [{"id": 42, "type": "user"}]
    assert fields[3]["value"] == "15.1 08:00"
    await submit_fields(
        form,
        interaction,
        [
            {"value": "Готовим VTT"},
            {"value": "Обновить мир\nВыгрузить копию"},
            {"values": ["42", "43"]},
            {"value": "20.4 19:00"},
        ],
        people=[interaction.user, assignee],
    )
    task = await planner.task(task_id)
    assert task["title"] == "Готовим VTT"
    assert task["description"] == "Обновить мир\nВыгрузить копию"
    assert assignee_ids(task) == [42, 43]
    local_due = datetime.fromtimestamp(task["deadline"], ZoneInfo("UTC"))
    assert (local_due.day, local_due.month, local_due.hour) == (20, 4, 19)
    refreshed = interaction.edit_original_response.await_args.kwargs
    assert refreshed["view"] is settings
    assert "**Дедлайн** · 20.4 19:00" in refreshed["embed"].description
    channel.send.assert_not_awaited()

    form = await open_form(settings, interaction, "Поля задачи")
    await planner.change_task(task_id, 43, description="Важная правка коллеги")
    await submit_fields(
        form,
        interaction,
        [
            {"value": "Переносим VTT"},
            {"value": task["description"]},
            {"values": []},
            {"value": ""},
        ],
    )
    task = await planner.task(task_id)
    assert task["title"] == "Переносим VTT"
    assert task["description"] == "Важная правка коллеги"
    assert task["deadline"] is None and not assignee_ids(task)


async def test_edit_task_links_from_settings_rejects_cycles(task_ui, planner, eid):
    view, interaction, _, _ = task_ui
    parent = await planner.add_task(eid, "Большая задача", 42, None, None, 42)
    prerequisite = await planner.add_task(eid, "Первый шаг", 42, None, None, 42)
    task_id = await planner.add_task(eid, "Маленькая задача", 42, None, None, 42)
    settings = TaskSettings(view.bot, interaction.user.id, task_id)
    form = await open_form(settings, interaction, "Связи")
    await submit_fields(form, interaction, [{"value": f"#{parent}"}, {"value": str(prerequisite)}])
    task = await planner.task(task_id)
    assert (task["parent_id"], task["depends_on"]) == (parent, prerequisite)
    links = (await settings.render()).fields[0].value
    assert "Большая задача" in links and "Первый шаг" in links

    form = await open_form(settings, interaction, "Связи")
    await submit_fields(form, interaction, [{"value": str(parent)}, {"value": str(parent)}])
    assert "цикл" in interaction.response.send_message.await_args.args[0]
    assert (await planner.task(task_id))["depends_on"] == prerequisite


async def test_task_card_keeps_its_own_notes_and_blocker_history(task_ui, planner, eid):
    view, interaction, assignee, channel = task_ui
    task_id = await planner.add_task(eid, "Проверить мир", 42, None, None, 42)
    other_task = await planner.add_task(eid, "Другие дела", 43, None, None, 43)
    await planner.note(eid, 43, "На всё событие")
    await planner.note(eid, 43, "Чужая заметка", task_id=other_task)
    await planner.change_task(other_task, 43, state="blocked", problem="Чужая проблема")
    settings = TaskSettings(view.bot, interaction.user.id, task_id)

    await settings.render()
    assert "Добавить заметку" not in [getattr(item, "label", "") for item in settings.children]
    form = await open_form(settings, interaction, "Проблема")
    await submit_fields(
        form, interaction, [{"value": "Наша проблема"}, {"values": []}, {"values": []}]
    )
    assert (await planner.task(task_id))["problem"]
    assert "Наша проблема" in (await settings.render()).fields[-1].value
    active_problem_form = await open_form(settings, interaction, "Проблема")
    assert active_problem_form.text.default == "Наша проблема"
    await set_task_stage(settings, interaction, "todo")
    assert (await planner.task(task_id))["problem"] == ""
    for label, entry in (("Проблемы · 1", "Наша проблема"),):
        await click_button(settings, interaction, label)
        embed = interaction.followup.send.await_args.kwargs["embed"]
        assert entry in embed.description
        assert "<@42>" in embed.description
        assert embed.footer.text == "1/1"


async def test_event_can_have_more_than_one_organizer(task_ui, planner, eid):
    view, interaction, assignee, _ = task_ui
    await click_button(view, interaction, "Действия события")
    actions = interaction.edit_original_response.await_args.kwargs["view"]
    form = await open_form(actions, interaction, "Ответственные")
    await submit_fields(
        form,
        interaction,
        [{"values": ["42", "43"]}],
        people=[interaction.user, assignee],
    )
    assert assignee_ids(await planner.event(eid)) == [42, 43]
    assert "Ведут событие · <@42> <@43>" in (await view.render()).description


async def test_edit_calendar_event_from_its_prefilled_card(task_ui, planner, eid):
    view, interaction, _, _ = task_ui
    form = await open_form(view, interaction, "Редактировать событие")
    fields = [item["component"] for item in form.to_dict()["components"]]
    assert len(fields) == 3
    assert fields[0]["value"] == "Закрытый турнир"
    assert fields[2]["value"]
    await submit_fields(
        form,
        interaction,
        [
            {"value": "Новый турнир"},
            {"value": "Как играем\nГде встречаемся"},
            {"value": "2030-04-20 19:00"},
        ],
    )
    event = await planner.event(eid)
    assert event["title"] == "Новый турнир"
    assert json.loads(event["group_names"]) == ["Секретная группа"]
    assert event["description"] == "Как играем\nГде встречаемся"
    assert event["ends"] - event["starts"] == 10_000
    assert "Как играем" in interaction.edit_original_response.await_args.kwargs["embed"].description

    form = await open_form(view, interaction, "Редактировать событие")
    data = [{"value": value} for value in form.initial.values()]
    data[1] = {"value": ""}
    await submit_fields(form, interaction, data)
    event = await planner.event(eid)
    assert event["description"] == "Как играем\nГде встречаемся"

    form = await open_form(view, interaction, "Редактировать событие")
    interaction.user.roles = []
    data[0] = {"value": "Запрещённая правка"}
    await submit_fields(form, interaction, data)
    assert (await planner.event(eid))["title"] == "Новый турнир"


@pytest.mark.parametrize("mention_role", [True, False])
async def test_publication_requires_confirmation_then_posts_and_remembers_settings(
    task_ui, mention_role
):
    view, interaction, _, channel = task_ui
    bot = view.bot
    now = int(time.time())
    await bot.planner.edit_event(view.event_id, 42, starts=now + 3600, ends=now + 7200)
    role = Mock(spec=discord.Role, id=55, mention="<@&55>", mentionable=True)
    interaction.guild.get_role = {55: role}.get

    voice = Mock(spec=discord.VoiceChannel, id=77)
    interaction.guild.get_channel = {123: channel, 77: voice}.get

    async def create(**options):
        assert options["channel"] is voice and "location" not in options
        assert options["image"] == b"GIF89atest"
        return SimpleNamespace(
            id=456,
            name=options["name"],
            description=options.get("description"),
            start_time=options["start_time"],
            end_time=options["end_time"],
            status=discord.EventStatus.scheduled,
        )

    interaction.guild.create_scheduled_event = AsyncMock(side_effect=create)
    client = discord.Client(intents=discord.Intents.none())
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    group = bot.tree.get_command("с").get_command("событие")
    command = group.get_command("анонсировать")
    cover = Mock(
        spec=discord.Attachment, id=124, size=100, read=AsyncMock(return_value=b"GIF89atest")
    )
    options = dict(
        событие=view.event_id,
        канал=voice,
        обложка=cover,
        пост_канал=channel,
        пост_роль=role if mention_role else None,
    )
    await command.callback(interaction, **options)
    preview = interaction.followup.send.await_args.kwargs
    assert preview["ephemeral"] and "видно участникам" in preview["embed"].description
    interaction.guild.create_scheduled_event.assert_not_awaited()
    cover.read.assert_not_awaited()
    await preview["view"].cancel.callback(interaction)
    interaction.guild.create_scheduled_event.assert_not_awaited()

    await command.callback(interaction, **options)
    prompt = interaction.followup.send.await_args.kwargs["view"]
    interaction.response.defer.side_effect = discord.HTTPException(
        SimpleNamespace(status=400, reason="Bad Request"),
        {"code": 40060, "message": "Interaction has already been acknowledged."},
    )
    await prompt.confirm.callback(interaction)
    cover.read.assert_not_awaited()
    interaction.guild.create_scheduled_event.assert_not_awaited()
    interaction.response.defer.side_effect = None
    await prompt.confirm.callback(interaction)
    cover.read.assert_awaited_once()
    interaction.guild.create_scheduled_event.assert_awaited_once()
    assert "https://discord.com/events/1/456" in channel.send.await_args.args[0]
    assert "«Интересно»" in channel.send.await_args.args[0]
    mentions = channel.send.await_args.kwargs["allowed_mentions"].to_dict()
    assert mentions.get("roles", []) == ([55] if mention_role else [])
    channel.send.assert_awaited_once()
    assert await bot.db.one("SELECT channel_id,role_id FROM announcement_defaults") == {
        "channel_id": 123,
        "role_id": 55 if mention_role else None,
    }
    await prompt.confirm.callback(interaction)
    await command.callback(interaction, событие=view.event_id)
    assert "уже опубликовано" in interaction.followup.send.await_args.args[0]
    interaction.guild.create_scheduled_event.assert_awaited_once()
    channel.send.assert_awaited_once()
    changed_role = Mock(spec=discord.Role, id=56, mention="<@&56>", mentionable=True)
    interaction.guild.get_role = {55: role, 56: changed_role}.get
    interaction.guild.owner_id = interaction.user.id
    await group.get_command("настройки_поста").callback(interaction, роль=changed_role)
    assert (await bot.db.one("SELECT role_id FROM announcement_defaults"))["role_id"] == 56
    assert (await bot.db.one("SELECT status FROM event_announcements"))["status"] == "sent"
    await client.close()


async def test_canceled_event_card_drops_old_discord_link(task_ui, eid):
    view, _, _, _ = task_ui
    await view.bot.db.write("UPDATE events SET discord_id=500,state='canceled' WHERE id=?", (eid,))
    await view.render()
    assert all(getattr(item, "url", None) is None for item in view.children)


async def test_calendar_panel_and_month_are_private(task_ui):
    task_view, interaction, _, channel = task_ui
    bot = task_view.bot
    interaction.channel = channel
    client = discord.Client(intents=discord.Intents.none())
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    calendar = bot.tree.get_command("с").get_command("календарь")
    assert bot.tree.get_command("календарь") is None
    await calendar.callback(interaction)
    interaction.response.defer.assert_awaited_with(ephemeral=True)
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True
    channel.send.assert_not_awaited()

    interaction.user.roles = []
    launcher = MonthView(bot, interaction.user.id)
    assert not await launcher.interaction_check(interaction)
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    await client.close()


@pytest.mark.parametrize("schedule", [{}, {"дата": "-", "время": "-"}])
async def test_internal_event_without_schedule_accepts_deadline_later(task_ui, planner, schedule):
    view, interaction, _, _ = task_ui
    client = discord.Client(intents=discord.Intents.none())
    bot = view.bot
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    events = bot.tree.get_command("с").get_command("событие")
    await events.get_command("добавить").callback(
        interaction, название="Джулиан", группа="Ивент", описание="Описание", **schedule
    )
    card = interaction.followup.send.await_args.kwargs["view"]
    event = await planner.event(card.event_id)
    assert event["starts"] is event["ends"] is event["deadline"] is None
    assert "Без расписания" in interaction.followup.send.await_args.kwargs["embed"].description
    assert "Джулиан" in (await EventsView(bot, 42, "").render()).description
    with pytest.raises(UserError, match="дату и время начала"):
        await bot.roles.announce(card.event_id, None, 42)

    modal = await open_form(card, interaction, "Дедлайн события")
    await submit_fields(modal, interaction, [{"value": "2030-04-21"}])
    result = await planner.event(card.event_id)
    due = datetime.fromtimestamp(result["deadline"], ZoneInfo("UTC"))
    assert (due.hour, due.minute) == (23, 59)
    assert result["starts"] is None
    form = await open_form(card, interaction, "Редактировать событие")
    data = [{"value": value} for value in form.initial.values()]
    data[2] = {"value": "2030-04-20 19:00"}
    await submit_fields(form, interaction, data)
    assert (await planner.event(card.event_id))["starts"] is not None
    form = await open_form(card, interaction, "Редактировать событие")
    data[2] = {"value": ""}
    await submit_fields(form, interaction, data)
    await submit_fields(
        await open_form(card, interaction, "Дедлайн события"), interaction, [{"value": "-"}]
    )
    result = await planner.event(card.event_id)
    assert result["starts"] is result["ends"] is result["deadline"] is None
    await client.close()


async def test_event_creation_with_schedule_and_groups(task_ui, planner):
    view, interaction, _, _ = task_ui
    client = discord.Client(intents=discord.Intents.none())
    bot = view.bot
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    group = bot.tree.get_command("с").get_command("событие")
    create = group.get_command("добавить")
    await create.callback(
        interaction,
        название="Новый ивент",
        группа="Ивент",
        дата="2030-04-20",
        время="19:00",
        описание="Ура!",
    )
    event = next(event for event in await planner.all_events() if event["title"] == "Новый ивент")
    assert event["open_end"] and event["description"] == "Ура!"

    assert json.loads(event["group_names"]) == ["Ивент"]
    assert group.get_command("настройки") is None
    await client.close()


async def test_open_event_accepts_title_and_opens_picker_without_argument(task_ui):
    view, interaction, _, _ = task_ui
    client = discord.Client(intents=discord.Intents.none())
    bot = view.bot
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    group = bot.tree.get_command("с").get_command("событие")
    command = group.get_command("открыть")
    options = command.to_dict(group)["options"]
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


async def test_group_navigation_expands_nested_tasks_and_keeps_status_controls(
    task_ui, planner, eid
):
    view, interaction, _, channel = task_ui
    bot = view.bot
    client = discord.Client(intents=discord.Intents.none())
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    groups = bot.tree.get_command("с").get_command("группа")
    await groups.get_command("показать").callback(interaction)
    menu = interaction.followup.send.await_args.kwargs["view"]
    assert isinstance(menu, GroupsView) and interaction.followup.send.await_args.kwargs["ephemeral"]
    assert {"#2 · Дискорд", "#1 · Ивент"} <= {option.label for option in menu.children[0].options}

    parent = await planner.add_task(eid, "Основная задача", 42, None, None, 42)
    child = await planner.add_task(eid, "Первая подзадача", 42, parent, None, 42)
    grandchild = await planner.add_task(eid, "Следующий уровень", 42, child, None, 42)
    original = await planner.group("Секретная группа")
    await choose_values(menu, interaction, original["id"])
    group_events = interaction.edit_original_response.await_args.kwargs["view"]
    assert interaction.edit_original_response.await_args.kwargs["embed"].title.endswith(
        "Секретная группа"
    )
    await choose_values(group_events, interaction, eid)
    card = interaction.edit_original_response.await_args.kwargs["view"]
    assert card.return_to is group_events
    assert [r.value.splitlines()[0] for r in (await card.render()).fields] == ["Основная задача"]
    await click_button(card, interaction, "Раскрыть")
    assert "Первая подзадача" in str(
        interaction.edit_original_response.await_args.kwargs["embed"].to_dict()
    )
    assert "Следующий уровень" not in str((await card.render()).to_dict())
    await choose_values(card, interaction, child)
    await click_button(card, interaction, "Раскрыть")
    await choose_values(card, interaction, grandchild)
    await set_task_stage(card, interaction, "completed")
    refreshed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "Следующий уровень" not in str(refreshed.to_dict())
    assert grandchild not in {r["id"] for r in card.rows}
    await click_button(card, interaction, "Показать завершённые и отменённые")
    refreshed = interaction.edit_original_response.await_args.kwargs["embed"]
    await choose_values(card, interaction, grandchild)
    assert any(
        "Следующий уровень" in field.value and "Завершено" in field.value
        for field in refreshed.fields
    )
    assert (await planner.task(grandchild))["state"] == "done"
    await click_button(card, interaction, "Открыть")
    task_view = interaction.edit_original_response.await_args.kwargs["view"]
    await click_button(task_view, interaction, "К событию")
    assert interaction.edit_original_response.await_args.kwargs["view"] is card
    await choose_values(card, interaction, child)
    await click_button(card, interaction, "Свернуть")
    assert "Следующий уровень" not in str((await card.render()).to_dict())
    await click_button(card, interaction, "К группе")
    assert interaction.edit_original_response.await_args.kwargs["view"] is group_events
    channel.send.assert_not_awaited()
    await client.close()


async def test_groups_select_changes_across_pages_and_move_keeps_other_memberships(
    task_ui, planner, db, eid
):
    card, interaction, _, _ = task_ui
    bot = card.bot
    client = discord.Client(intents=discord.Intents.none())
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    group = bot.tree.get_command("с").get_command("группа")
    for number in range(8):
        await planner.add_group(f"A {number}", "MEM", actor=42)
    await group.get_command("добавить").callback(
        interaction, название="  Наша группа  ", сторона="MEM"
    )
    custom = await planner.group("наша ГРУППА")
    first = await planner.group("A 0")
    discord_group = await planner.group("Дискорд")
    event_group = await planner.group("Ивент")
    secret = await planner.group("Секретная группа")
    await click_button(card, interaction, "Группы")
    picker = interaction.edit_original_response.await_args.kwargs["view"]
    await choose_values(picker, interaction, first["id"])
    await click_button(picker, interaction, "›")
    await choose_values(picker, interaction, discord_group["id"], event_group["id"])
    assert await planner.event_group_ids(eid) == {secret["id"]}
    await click_button(picker, interaction, "Сохранить")
    assert await planner.event_group_ids(eid) == {
        first["id"],
        discord_group["id"],
        event_group["id"],
    }
    await group.get_command("перенести").callback(
        interaction, событие=eid, из_группы="дискорд", в_группу="НАША ГРУППА"
    )
    assert await planner.event_group_ids(eid) == {first["id"], event_group["id"], custom["id"]}
    assert not await planner.all_events(group_id=discord_group["id"])
    assert [row["id"] for row in await planner.all_events(group_id=custom["id"])] == [eid]
    await group.get_command("показать").callback(interaction, группа="наша группа")
    assert "Закрытый турнир" in interaction.followup.send.await_args.kwargs["embed"].description
    entries = await db.rows("SELECT * FROM journal_outbox WHERE operation='event.groups'")
    assert len(entries) == 2 and all(entry["actor_id"] == 42 for entry in entries)
    await client.close()


async def test_create_in_group_then_rename_and_remove_its_membership(task_ui, planner):
    view, interaction, _, _ = task_ui
    bot = view.bot
    client = discord.Client(intents=discord.Intents.none())
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    group = bot.tree.get_command("с").get_command("группа")
    await group.get_command("показать").callback(interaction, группа="Дискорд")
    events = interaction.followup.send.await_args.kwargs["view"]
    create = await open_form(events, interaction, "Создать событие")
    await submit_fields(
        create,
        interaction,
        [{"value": value} for value in ("Новое событие", "Описание", "", "", "20 мин, 2 дня")],
    )
    card = interaction.edit_original_response.await_args.kwargs["view"]
    event_id = card.event_id
    await group.get_command("переименовать").callback(
        interaction,
        группа="Дискорд",
        название="Дискорд проекты",
    )
    assert json.loads((await planner.event(event_id))["group_names"]) == ["Дискорд проекты"]
    assert (await events.render()).title.endswith("Дискорд проекты")
    remove = group.get_command("удалить")
    with pytest.raises(UserError, match="подтвердить"):
        await remove.callback(interaction, группа="Дискорд проекты", подтвердить=False)
    with pytest.raises(UserError, match="последняя группа"):
        await remove.callback(interaction, группа="Дискорд проекты", подтвердить=True)
    alternate = await planner.group("Ивент")
    await planner.change_event_groups(event_id, 42, add=[alternate["id"]])
    await remove.callback(interaction, группа="Дискорд проекты", подтвердить=True)
    assert json.loads((await planner.event(event_id))["group_names"]) == ["Ивент"]
    assert (await events.render()).title == "Группа удалена"
    assert "Дискорд" not in {item["name"] for item in await planner.groups()}
    await client.close()


async def test_critical_event_and_note_actions_require_command_and_organizer(task_ui, planner, db):
    view, interaction, _, channel = task_ui
    bot = view.bot
    client = discord.Client(intents=discord.Intents.none())
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    event_id = view.event_id
    events = bot.tree.get_command("с").get_command("событие")
    assert bot.tree.get_command("журнал") is None
    interaction.user.roles = []
    with pytest.raises(UserError, match="роли организатора"):
        await events.get_command("удалить").callback(
            interaction, событие=event_id, подтвердить=True
        )
    interaction.user.roles = [SimpleNamespace(id=3)]
    actions = EventActions(view)
    await actions.render()
    assert not any(getattr(component, "label", "") == "В архив" for component in actions.children)
    stage = actions.children[0]
    assert {option.value for option in stage.options} == {
        "draft",
        "planning",
        "done",
        "canceled",
        "announce",
    }
    stage._values = ["canceled"]
    await stage.callback(interaction)
    prompt = interaction.response.edit_message.await_args.kwargs["view"]
    assert (await planner.event(event_id))["state"] != "canceled"
    interaction.user.roles = []
    with pytest.raises(UserError):
        await prompt.confirm.callback(interaction)
    interaction.user.roles = [SimpleNamespace(id=3)]

    await events.get_command("отменить").callback(interaction, событие=event_id, подтвердить=True)
    assert (await planner.event(event_id))["state"] == "canceled"
    await events.get_command("удалить").callback(interaction, событие=event_id, подтвердить=True)
    assert await planner.event(event_id) is None
    change = await db.one(
        "SELECT id FROM changes WHERE operation='event.archive' AND object_id=?", (event_id,)
    )
    grep = bot.tree.get_command("с").get_command("сервис").get_command("откат")
    arguments = dict(действие=change["id"], причина="Вернуть событие")
    with pytest.raises(UserError, match="владельцу"):
        await grep.callback(interaction, **arguments)
    interaction.guild.owner_id = interaction.user.id
    await grep.callback(interaction, **arguments)
    restore = interaction.followup.send.await_args.kwargs["view"]
    await restore.restore.callback(interaction)
    assert await planner.event(event_id) is not None
    channel.send.assert_not_awaited()
    await client.close()


async def test_reminder_modal_sets_multiple_offsets_and_task_card_can_opt_out(task_ui, planner):
    view, interaction, assignee, channel = task_ui
    bot = view.bot
    client = discord.Client(intents=discord.Intents.none())
    bot.tree = discord.app_commands.CommandTree(client)
    install_commands(bot)
    role = Mock(spec=discord.Role, id=55, mention="<@&55>", mentionable=True)
    interaction.guild.get_role = {role.id: role}.get
    reminder = bot.tree.get_command("с").get_command("напоминания")
    interaction.guild.owner_id = interaction.user.id
    await reminder.get_command("настроить").callback(interaction, тип="internal")
    form = interaction.response.send_modal.await_args.args[0]
    await submit_fields(
        form,
        interaction,
        [{"values": items} for items in (["1440", "15"], ["123"], ["55"], ["both"], ["43"])],
        channel=channel,
        people=(assignee,),
        role=role,
    )
    settings = await bot.notifier.settings("internal")
    assert settings["send_dm"]
    assert settings["offsets"] == [15, 1440] and settings["channel_id"] == 123
    assert settings["role_id"] == 55 and settings["user_id"] == 43
    task_id = await planner.add_task(view.event_id, "Новая задача", None, None, None, 42)
    task_view = TaskSettings(bot, 42, task_id)
    form = await open_form(task_view, interaction, "Напоминания")
    await submit_fields(
        form,
        interaction,
        [
            {"values": ["custom"]},
            {"values": []},
            {"value": "2 дня, 30 мин"},
            {"values": ["123"]},
            {"values": []},
        ],
        channel=channel,
    )
    task = await planner.task(task_id)
    assert task["reminder_mode"] == "custom"
    assert json.loads(task["reminder_config"])["offsets"] == [30, 2880]
    reopened = await open_form(task_view, interaction, "Напоминания")
    assert str(reopened.intervals) == "30 мин, 2880 мин"
    assert reopened.channel.default_values[0].id == 123
    await client.close()


async def test_card_completes_internal_work_and_member_attendance(task_ui, planner, eid):
    card, i, *_ = task_ui

    async def transition(view, stage):
        await view.render()
        menu = next(
            c
            for c in view.children
            if getattr(c, "placeholder", None) in ("Статус мита", "Статус события")
        )
        menu._values = [stage]
        await menu.callback(i)

    await planner.add_group("Команда", "ADM", actor=42)
    internal = await planner.create_event(
        "План", None, None, "Команда", None, 42, description="Подготовка"
    )
    admin = TaskView(card.bot, 42, internal)
    assert "ADM" in (await admin.render()).description
    tid = await planner.add_task(internal, "Тест", None, None, None, 42)
    await click_button(admin, i, "Задачи")
    project = i.edit_original_response.await_args.kwargs["view"]
    assert "В очереди" in (await project.render()).fields[0].value
    await planner.change_task(tid, 42, state="blocked", problem="Проверка")
    assert "Проблема" in (await project.render()).fields[0].value
    await transition(admin, "done")
    form = i.response.send_modal.await_args.args[0]
    form.summary._value = "Определили следующие шаги"
    with pytest.raises(UserError):
        await form.on_submit(i)
    await planner.change_task(tid, 42, state="todo")
    await set_task_stage(project, i, "completed")
    await transition(admin, "done")
    form = i.response.send_modal.await_args.args[0]
    form.summary._value = "Определили следующие шаги"
    await form.on_submit(i)
    assert (await planner.event(internal))["state"] == "done"
    assert not await card.bot.db.one("SELECT 1 FROM event_closures")
    assert "MEM" in (await card.render()).description
    await transition(card, "done")
    panel = i.edit_original_response.await_args.kwargs["view"]
    assert (await planner.event(eid))["state"] != "done"
    panel.additional = {43}
    await click_button(panel, i, "Записать отметки")
    assert (await planner.event(eid))["state"] == "done"
    assert await card.bot.db.one("SELECT 1 FROM attendance WHERE user_id=43 AND status='present'")
    assert await card.bot.db.one("SELECT 1 FROM jobs WHERE kind='review_setup'")


async def test_card_announcement_requires_two_confirmations(task_ui):
    from eventops.ui import CardAnnouncement, PublishConfirmation

    card, i, _, channel = task_ui
    voice = Mock(spec=discord.VoiceChannel, id=77)
    i.guild.get_channel = {77: voice, 123: channel}.get
    card.bot.roles.announce = AsyncMock(return_value=987)
    card.bot.notifier.post_announcement = AsyncMock(return_value="sent")
    await card.bot.planner.edit_event(
        card.event_id, 42, starts=int(time.time()) + 3600, ends=int(time.time()) + 7200
    )
    await card.render()
    menu = next(c for c in card.children if getattr(c, "placeholder", None) == "Статус события")
    menu._values = ["announce"]
    await menu.callback(i)
    form = i.response.send_modal.await_args.args[0]
    assert isinstance(form, CardAnnouncement)
    form.voice._values = [voice]
    form.post._values = [channel]
    await form.on_submit(i)
    card.bot.roles.announce.assert_not_awaited()
    final = i.edit_original_response.await_args.kwargs["view"]
    assert isinstance(final, PublishConfirmation) and final.post == (123, None)
    i.user.roles = []
    with pytest.raises(UserError):
        await final.confirm.callback(i)
    card.bot.roles.announce.assert_not_awaited()
    i.user.roles = [SimpleNamespace(id=3)]
    await final.confirm.callback(i)
    await final.confirm.callback(i)
    card.bot.roles.announce.assert_awaited_once()


async def test_restore_canceled_event_from_status(task_ui, planner, eid):
    import asyncio

    card, interaction, _, _ = task_ui
    card.bot.roles.lock = asyncio.Lock()
    task = await planner.add_task(eid, "Список", None, None, None, 42)
    await card.bot.db.write("UPDATE events SET discord_id=500,state='canceled' WHERE id=?", (eid,))
    await card.render()
    status = next(
        item for item in card.children if getattr(item, "placeholder", "") == "Статус события"
    )
    status._handle_submit(interaction, {"values": ["restore"]}, {})
    await status.callback(interaction)
    prompt = interaction.response.edit_message.await_args.kwargs["view"]
    interaction.user.roles = []
    with pytest.raises(UserError):
        await prompt.confirm.callback(interaction)
    interaction.user.roles = [SimpleNamespace(id=3)]
    await prompt.confirm.callback(interaction)
    assert (await planner.event(eid))["discord_id"] is None
    assert (await planner.event(eid))["state"] == "draft"
    assert (await planner.task(task))["event_id"] == eid
    assert await card.bot.db.one("SELECT 1 FROM superseded_events WHERE discord_id=500")
    await planner.sync_native(dict(id=500, title="Старое", starts=1, ends=2, status="canceled"))
    assert [row["id"] for row in await planner.all_events()] == [eid]


async def test_post_edit_claims_before_discord_write(task_ui):
    import asyncio

    from eventops.deliveries import install_delivery

    card, interaction, _, channel = task_ui
    group = discord.app_commands.Group(name="с", description="Организатор")
    client = discord.Client(intents=discord.Intents.none())
    card.bot.tree = discord.app_commands.CommandTree(client)
    install_delivery(card.bot, group)
    card.bot.user = SimpleNamespace(id=100)
    post = SimpleNamespace(
        id=9876,
        channel=channel,
        author=SimpleNamespace(id=101),
        type=discord.MessageType.default,
        content="Исходный пост",
        webhook_id=None,
        components=[],
        embeds=[],
        edited_at=None,
        jump_url="https://discord.com/channels/1/123/9876",
        edit=AsyncMock(),
    )
    channel.fetch_message = AsyncMock(return_value=post)
    command = group.get_command("пост").callback
    with pytest.raises(UserError):
        await command(interaction, channel, "Новый текст", править=str(post.id))
    post.author.id = 100
    interaction.channel_id = channel.id
    menu = card.bot.tree.get_command("Редактировать пост", type=discord.AppCommandType.message)
    interaction.user.roles = []
    with pytest.raises(UserError):
        await menu.callback(interaction, post)
    interaction.user.roles = [SimpleNamespace(id=3)]
    await menu.callback(interaction, post)
    form = interaction.response.send_modal.await_args.args[0]
    assert str(form.text) == post.content
    form.text._value = "Новый текст @everyone"
    await form.on_submit(interaction)
    preview = interaction.followup.send.await_args.kwargs["view"]
    post.edit.assert_not_awaited()
    await client.close()

    entered = asyncio.Event()
    release = asyncio.Event()

    async def hide(**kwargs):
        assert kwargs["view"] is None
        entered.set()
        await release.wait()

    interaction.edit_original_response.side_effect = hide
    first = asyncio.create_task(preview.confirm.callback(interaction))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(UserError):
            await preview.confirm.callback(interaction)
        post.edit.assert_not_awaited()
    finally:
        release.set()
        await first
    post.edit.assert_awaited_once()
    assert post.edit.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
    assert "attachments" not in post.edit.await_args.kwargs
    assert await card.bot.db.one("SELECT 1 FROM journal_outbox WHERE operation='post.edit'")


async def test_project_delivery_by_member_role_or_assignees(task_ui, db, planner):
    from eventops.deliveries import delivery_body

    root, i, member, _ = task_ui
    role = Mock(spec=discord.Role, id=8, guild=i.guild, members=[member])
    member.roles = [role]
    other = Mock(spec=discord.Member, id=44, bot=False)
    task_role = Mock(spec=discord.Role, id=9, guild=i.guild, members=[other])
    other.roles = [task_role]
    i.guild.get_member = {42: i.user, 43: member, 44: other}.get
    i.guild.get_role = {8: role, 9: task_role}.get
    i.guild.fetch_member = AsyncMock(side_effect=i.guild.get_member)
    group = await planner.add_group("Разработка", "ADM", actor=42)
    project = await planner.create_event(
        "Проект для рассылки",
        None,
        None,
        None,
        42,
        42,
        group_id=group["id"],
        description="Цель проекта",
        project=True,
    )
    full_title = "Открытая " + "А" * 151
    parent = await planner.add_task(project, full_title, member.id, None, None, 42)
    child = await planner.add_task(
        project,
        "Подзадача",
        member.id,
        parent,
        None,
        42,
        description="Подготовить черновик",
        roles=[task_role.id],
    )
    for title, status in (("Закрытая", "completed"), ("Снятая", "canceled")):
        task = await planner.add_task(project, title, i.user.id, None, None, 42)
        await planner.change_task(task, 42, state=status)
    card = TaskView(root.bot, 42, project)
    card.expanded.add(parent)
    fields = (await card.render()).fields
    names = {field.name.split()[-1]: field.value.splitlines()[0].strip() for field in fields}
    assert names[f"ADM-{group['id']}РАЗ-{parent}"] == full_title
    assert names[f"ADM-{group['id']}РАЗ-{child}"] == "Подзадача"
    await click_button(card, i, "Отправить проект")
    form = i.response.send_modal.await_args.args[0]
    for values, expected in (([], [43, 44]), ([member], [43]), ([role], [43])):
        form.recipient._values = values
        await form.on_submit(i)
        preview = i.followup.send.await_args.kwargs
        assert "Открытых задач · 2" in preview["content"]
        assert [uid for _, uid, _ in preview["view"].targets] == expected
        if not values:
            data = preview["view"].targets[0][2]
            default_row = {"actor_id": 42, "kind": "dm", "target": 44, "data": json.dumps(data)}
            assert (await delivery_body(root.bot, i.guild, default_row))[0] is other
            assert await delivery_body(root.bot, i.guild, default_row | {"target": 42}) is None
            other.roles = []
            assert await delivery_body(root.bot, i.guild, default_row) is None
    assert not await db.rows("SELECT * FROM deliveries")
    confirmation = preview["view"]
    await confirmation.confirm.callback(i)
    with pytest.raises(UserError, match="закрыто"):
        await confirmation.confirm.callback(i)
    (row,) = await db.rows("SELECT * FROM deliveries")
    recipient, body, options = await delivery_body(root.bot, i.guild, row)
    assert recipient is member
    assert "Открытая" in body and "Подготовить черновик" in body
    assert "Закрытая" not in body and "Снятая" not in body
    assert options["allowed_mentions"].to_dict() == {"parse": []}
    await planner.change_task(parent, 42, description="А" * 1400)
    await planner.change_task(child, 42, description="Б" * 1400)
    _, body, options = await delivery_body(root.bot, i.guild, row)
    assert len(body) < 2000
    report = options["file"].fp.read().decode("utf-8-sig")
    assert "А" * 1400 in report and "Б" * 1400 in report
    for status in ("done", "canceled", "planning"):
        await db.write("UPDATE events SET state=? WHERE id=?", (status, project))
        assert (await delivery_body(root.bot, i.guild, row) is None) == (status != "planning")
    member.roles.clear()
    assert await delivery_body(root.bot, i.guild, row) is None
