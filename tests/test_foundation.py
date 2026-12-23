import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest

from eventops.bot import EventBot
from eventops.config import Config
from eventops.db import Database
from eventops.domain import Planner, UserError
from eventops.settings import SetupConfirmation, load_settings, read_cover
from eventops.setup_wizard import GroupForm, SetupWizard


async def test_empty_install_side_boundaries_and_atomic_audit(tmp_path):
    db = Database(tmp_path / "empty.db", guild_id=7)
    await db.open()
    try:
        planner = Planner(db)
        assert not await planner.groups()
        assert not await planner.all_events()
        native = dict(id=19, title="Discord", starts=100, ends=200, status="scheduled")
        assert await planner.sync_native(native) is None
        with pytest.raises(UserError, match="группу"):
            await planner.create_event("План", 100, 200, None, 1, 1, description="Описание")
        adm = await planner.add_group("Команда", "ADM", actor=1)
        mem = await planner.add_group("Игроки", "MEM", actor=1, native_import=True)
        eid = await planner.create_event(
            "Закрытая подготовка", 100, 200, adm["name"], 1, 1, description="Описание"
        )
        assert not await planner.list_events(0, 300, private=False)
        assert [x["id"] for x in await planner.list_events(0, 300, private=True)] == [eid]
        for removed in ([], [adm["id"]]):
            with pytest.raises(UserError):
                await planner.change_event_groups(eid, 1, add=[mem["id"]], remove=removed)
        with pytest.raises(UserError):
            await planner.change_event_groups(eid, 1, remove=[adm["id"]])
        assert await planner.event_group_ids(eid) == {adm["id"]}
        assert (await planner.event(await planner.sync_native(native)))["side"] == "MEM"
        await asyncio.gather(
            planner.edit_event(eid, 1, title="План 2"), planner.edit_event(eid, 2, title="План 3")
        )
        rows = await db.rows(
            "SELECT * FROM changes WHERE object_type='event' AND object_id=? ORDER BY id", (eid,)
        )
        assert [r["revision"] for r in rows] == [2, 3]
        assert {r["guild_id"] for r in rows} == {7}
        assert len({r["correlation"] for r in rows}) == 2
    finally:
        await db.close()


async def test_setup_checks_actor_revision_and_restart(tmp_path):
    path = Path(tmp_path) / "julian.db"
    cfg = Config("fake", 7, 0, 0, ZoneInfo("UTC"), path)
    bot = EventBot(cfg)
    await bot.db.open()
    try:
        await bot.db.write("UPDATE instance SET journal_channel=123 WHERE id=1")
        await load_settings(bot)
        guild = SimpleNamespace(id=7, owner_id=42)
        interaction = SimpleNamespace(
            guild=guild,
            guild_id=7,
            user=Mock(spec=discord.Member, id=43, bot=False, roles=[]),
            response=SimpleNamespace(defer=AsyncMock()),
            edit_original_response=AsyncMock(),
        )
        view = SetupConfirmation(bot, 42, 0, {"timezone": "Berlin"})
        apply = view.children[0].callback
        with pytest.raises(UserError, match="Куратор Julian"):
            await apply(interaction)
        interaction.user.id = 42
        await apply(interaction)
        assert str(bot.config.timezone) == "Europe/Berlin"
        with pytest.raises(UserError, match="подтверждение уже закрыто"):
            await apply(interaction)
        stale = SetupConfirmation(bot, 42, 0, {"timezone": "Moscow"})
        with pytest.raises(UserError, match="изменились"):
            await stale.confirm.callback(interaction)
        guild.owner_id = 43
        bot.config = replace(bot.config, setup_role_id=17)
        with pytest.raises(UserError, match="Куратор"):
            await apply(interaction)
    finally:
        await bot.close()
    restarted = EventBot(cfg)
    await restarted.db.open()
    try:
        await load_settings(restarted)
        assert str(restarted.config.timezone) == "Europe/Berlin"
        assert (
            len(
                await restarted.db.rows(
                    "SELECT * FROM journal_outbox WHERE operation='settings.edit'"
                )
            )
            == 1
        )
    finally:
        await restarted.close()


async def test_cover_checks_data_and_size():
    png = bytes.fromhex("89504e470d0a1a0a") + b"example"
    assert await read_cover(SimpleNamespace(size=len(png), read=AsyncMock(return_value=png))) == png
    with pytest.raises(UserError):
        await read_cover(SimpleNamespace(size=4, read=AsyncMock(return_value=b"text")))
    with pytest.raises(UserError):
        await read_cover(SimpleNamespace(size=9 * 1024 * 1024))


async def test_single_admin_command_opens_owner_wizard_and_group_form(tmp_path):
    bot = EventBot(Config("fake", 7, 0, 0, ZoneInfo("UTC"), tmp_path / "julian.db"))
    await bot.db.open()
    guild = SimpleNamespace(id=7, owner_id=42)
    user = Mock(spec=discord.Member, id=42)
    interaction = SimpleNamespace(
        guild=guild,
        guild_id=7,
        user=user,
        response=SimpleNamespace(defer=AsyncMock(), send_modal=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    try:
        command = bot.tree.get_command("с").get_command("джул")
        await command.callback(interaction)
        reply = interaction.followup.send.await_args.kwargs
        wizard = reply["view"]
        assert isinstance(wizard, SetupWizard) and reply["ephemeral"]
        button = next(
            child for child in wizard.children if getattr(child, "label", None) == "Создать группу"
        )
        await button.callback(interaction)
        form = interaction.response.send_modal.await_args.args[0]
        assert isinstance(form, GroupForm)
        form.name_input._value = "Календарь команды"
        form.side._handle_submit(interaction, {"values": ["ADM"]}, {})
        guild.owner_id = 43
        bot.config = replace(bot.config, setup_role_id=17)
        user.roles = []
        with pytest.raises(UserError, match="Куратор"):
            await form.on_submit(interaction)
        user.roles = [discord.Object(id=17)]
        await form.on_submit(interaction)
        group = await bot.db.one("SELECT name,side FROM groups WHERE id=?", (wizard.group_id,))
        assert group == {"name": "Календарь команды", "side": "ADM"}
        search = next(
            button for button in wizard.children if getattr(button, "label", "") == "Поиск"
        )
        await search.callback(interaction)
        form = interaction.response.send_modal.await_args.args[0]
        form.query._value = "где форум"
        await form.on_submit(interaction)
        assert wizard.step == 2
        controls = {getattr(button, "label", "") for button in wizard.children}
        assert {
            "Анонсы",
            "Шаблон отзывов",
            "Поддержка",
            "Каналы напоминаний",
            "Сбои доставки",
        } <= controls
        for step, label in enumerate(
            (
                "Выбрать роли",
                "Голосовой",
                "Изменить пояс",
                "Начало события только в календаре Julian",
                "Пункты для оценки",
            ),
            start=1,
        ):
            wizard.step = step
            await wizard.render()
            assert wizard.to_components()
            button = next(
                child for child in wizard.children if getattr(child, "label", None) == label
            )
            await button.callback(interaction)
            form = interaction.response.send_modal.await_args.args[0]
            assert 0 < len(form.to_dict()["components"]) <= 5
            if step == 4:
                channel = Mock(spec=discord.TextChannel, id=55, type=discord.ChannelType.text)
                channel.permissions_for.return_value = discord.Permissions(
                    view_channel=True, send_messages=True
                )
                guild.me = object()
                guild.get_channel = {55: channel}.get
                form.channel._handle_submit(interaction, {"values": ["55"]}, {})
                assert not hasattr(form, "unit")
                form.delivery._handle_submit(interaction, {"values": ["channel"]}, {})
                form.intervals._value = "15"
                await form.on_submit(interaction)
                assert await bot.db.one(
                    "SELECT channel_id,send_dm,role_id FROM group_event_reminders "
                    "WHERE group_id=? AND kind='internal'",
                    (wizard.group_id,),
                ) == {"channel_id": 55, "send_dm": 0, "role_id": None}
                assert "только канал" in (await wizard.render()).fields[0].value
    finally:
        await bot.close()


async def test_custom_welcome_preview_and_reset(tmp_path):
    from eventops.bot_feedback import WELCOME
    from eventops.setup_wizard import CHANNELS, WelcomeForm

    bot = EventBot(Config("fake", 7, 0, 0, ZoneInfo("UTC"), tmp_path / "welcome.db"))
    await bot.db.open()
    guild = SimpleNamespace(id=7, owner_id=42)
    user = Mock(spec=discord.Member, id=42, roles=[])
    i = SimpleNamespace(
        guild=guild, guild_id=7, user=user, response=AsyncMock(), edit_original_response=AsyncMock()
    )
    try:
        wizard = SetupWizard(bot, 42)
        wizard.step = CHANNELS
        await wizard.render()
        for uid, text in [(90, "Привет, **команда**!"), (91, "")]:
            form = WelcomeForm(wizard)
            form.text._value = text
            await form.on_submit(i)
            preview = i.response.edit_message.await_args.kwargs
            assert preview["embed"].description == (text or WELCOME)
            guild.owner_id = 43
            with pytest.raises(UserError):
                await preview["view"].save.callback(i)
            guild.owner_id = 42
            await preview["view"].save.callback(i)
            member = SimpleNamespace(id=uid, bot=False, guild=guild, send=AsyncMock())
            await bot.on_member_join(member)
            assert member.send.await_args.args == (text or WELCOME,)
    finally:
        await bot.db.close()
