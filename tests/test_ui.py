from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import discord
import pytest

from eventops.bot import EventBot
from eventops.config import Config
from eventops.help import HELP_SECTIONS, HelpView
from eventops.ui import (
    CalendarView,
    PublicPanel,
    SafeView,
    TaskView,
    calendar_embed,
    organizer,
)


async def test_public_embed_never_contains_private_metadata(planner, eid):
    rows = await planner.list_events(0, 2_000_000_000, private=False)
    public, _, _ = calendar_embed(rows, ZoneInfo("Europe/Moscow"), private=False)
    private, _, _ = calendar_embed(rows, ZoneInfo("Europe/Moscow"), private=True)
    text = str(public.to_dict())
    assert "Событие" in text
    for secret in ("Закрытый турнир", "Секретная группа", "<@42>", f"#{eid}"):
        assert secret not in text
    assert "Закрытый турнир" in str(private.to_dict())
    assert "Секретная группа" in str(private.to_dict())


async def test_calendar_pagination_does_not_drop_events(planner):
    for n in range(19):
        await planner.create_event(
            f"Event {n}", 100 + n, 500, "Ивент", 42, 42, description="Описание"
        )
    rows = await planner.list_events(0, 1000, private=True)
    count = 0
    for page in range(3):
        embed, actual, total = calendar_embed(rows, ZoneInfo("UTC"), private=True, page=page)
        assert actual == page and total == 3
        assert len(embed) <= 6000
        count += embed.description.count("**MEM-")
    assert count == 19


async def test_views_fit_discord_component_limits(db, planner, eid):
    bot = SimpleNamespace(db=db, planner=planner, config=SimpleNamespace(timezone=ZoneInfo("UTC")))
    for n in range(15):
        await planner.add_task(eid, f"Task {n}", 42, None, None, 42)
    view = TaskView(bot, 42, eid)
    embed = await view.render()
    assert len(embed) <= 6000
    assert len(embed.fields) == 6
    assert len(view.children) <= 25
    view.page = 2
    embed = await view.render()
    assert len(embed.fields) == 3
    calendar = CalendarView(bot, 42, 0, 2_000_000_000, True)
    assert (await calendar.render()).title == "Календарь организатора"
    assert PublicPanel(bot).is_persistent()
    view.stop()
    calendar.stop()


def member(role_ids=(), admin=False):
    value = SimpleNamespace(
        roles=[SimpleNamespace(id=i) for i in role_ids],
        guild_permissions=SimpleNamespace(administrator=admin),
    )
    # A minimal Discord Member without relying on private library constructors.
    from unittest.mock import Mock

    return Mock(
        spec=discord.Member, id=42, roles=value.roles, guild_permissions=value.guild_permissions
    )


@pytest.mark.parametrize(
    "roles,admin,expected",
    [
        ([], False, False),
        ([3], False, True),
        ([2], False, False),
        ([], True, False),
        ([3], True, True),
    ],
)
def test_organizer_access_uses_ids_not_role_names(roles, admin, expected):
    bot = SimpleNamespace(config=SimpleNamespace(guild_id=1, organizer_role_id=3))
    interaction = SimpleNamespace(
        guild_id=1, guild=SimpleNamespace(id=1, owner_id=99), user=member(roles, admin)
    )
    assert organizer(bot, interaction) is expected
    interaction.guild_id = 999
    assert not organizer(bot, interaction)


async def test_role_revocation_blocks_existing_view():
    from unittest.mock import AsyncMock

    bot = SimpleNamespace(config=SimpleNamespace(guild_id=1, organizer_role_id=3))
    user = member([])
    user.id = 42
    interaction = SimpleNamespace(
        guild_id=1,
        guild=SimpleNamespace(id=1, owner_id=99),
        user=user,
        response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()),
    )
    view = SafeView(bot, 42)
    assert not await view.interaction_check(interaction)
    interaction.response.send_message.assert_awaited_once()
    view.stop()


async def test_command_tree_constructs_and_serializes():
    bot = EventBot(Config("fake", 1, 2, 3, ZoneInfo("UTC"), Path("/tmp/unused.db")))
    commands = bot.tree.get_commands(type=discord.AppCommandType.chat_input)
    assert {c.name for c in commands} == {
        "с",
        "помощь",
        "гайд",
        "help",
        "я",
        "профиль",
        "персонажи",
        "фракция",
        "репутация",
        "ачивки",
    }
    post_edit = bot.tree.get_command("Редактировать пост", type=discord.AppCommandType.message)
    assert post_edit.to_dict(bot.tree)["default_member_permissions"] == 0
    for command in commands:
        payload = command.to_dict(bot.tree)
        assert payload["default_member_permissions"] == (
            None
            if command.name
            in (
                "профиль",
                "помощь",
                "гайд",
                "help",
                "я",
                "персонажи",
                "ачивки",
                "репутация",
                "фракция",
            )
            else 0
        )
        assert len(payload["description"]) <= 100
        assert len(payload.get("options", [])) <= 25

    registered = {
        command.qualified_name
        for command in bot.tree.walk_commands()
        if not isinstance(command, discord.app_commands.Group)
    }
    view = HelpView(bot, 42)
    interaction = SimpleNamespace(
        guild_id=1, guild=SimpleNamespace(id=1, owner_id=99), user=member([3])
    )
    documented = []
    for page, (_, _, _) in enumerate(HELP_SECTIONS):
        embed = view.render(interaction, page)
        assert len(embed) <= 6000
        documented.extend(field.name.removeprefix("/") for field in embed.fields)
        assert 1 <= len(embed.fields) <= 4
    assert set(documented) <= registered
    assert {name for _, _, entries in HELP_SECTIONS for name, _ in entries} == registered
    assert "с сервис откат" not in documented
    found = view.render(interaction, query="форум")
    assert any(field.name == "/с события" for field in found.fields)
    interaction.user = member([])
    assert not view.render(interaction, query="форум").fields
    assert bot.tree.get_command("помощь").callback is bot.tree.get_command("help").callback
    await bot.close()


async def test_both_help_commands_hide_commands_without_organizer_role():
    bot = EventBot(Config("fake", 1, 2, 3, ZoneInfo("UTC"), Path("/tmp/unused.db")))
    user = member()
    user.id = 42
    interaction = SimpleNamespace(
        guild_id=1,
        guild=SimpleNamespace(id=1, owner_id=99),
        user=user,
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )
    for name in ("помощь", "help"):
        await bot.tree.get_command(name).callback(interaction)
        message = interaction.response.send_message.await_args.kwargs
        assert message["ephemeral"]
        assert message["embed"].title == "Julian · Профиль"
        assert not any(field.name.startswith("/с") for field in message["embed"].fields)
        assert message["view"]

    user.roles = [SimpleNamespace(id=3)]
    await bot.tree.get_command("с").get_command("помощь").callback(interaction)
    view = interaction.response.send_message.await_args.kwargs["view"]
    next_page = next(item for item in view.children if getattr(item, "label", "") == "Дальше →")
    user.roles = []
    await next_page.callback(interaction)
    new = interaction.response.edit_message.await_args.kwargs
    assert new["embed"].title == "Julian · Участнику"
    assert not new["embed"].fields and new["view"] is None
    await bot.close()


async def test_long_note_is_visible_in_full_in_journal(db, planner, eid):
    from eventops.ui import AuditView

    text = "Подробная заметка " * 80
    await planner.note(eid, 42, text)
    bot = SimpleNamespace(db=db, planner=planner)
    view = AuditView(bot, 42, eid)
    embed = await view.render()
    assert text.strip() in embed.description
    assert "<@42>" in embed.description
    assert len(embed) <= 6000
    view.stop()
