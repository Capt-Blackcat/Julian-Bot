from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest

from eventops.bot import EventBot
from eventops.config import Config
from eventops.dashboard import ContributionCatalog, ContributionEditForm, OrganizerDashboard
from eventops.domain import UserError


async def test_contribution_catalog_create_edit_archive(tmp_path):
    bot = EventBot(Config("fake", 7, 0, 30, ZoneInfo("UTC"), tmp_path / "julian.db"))
    await bot.db.open()
    user = Mock(spec=discord.Member, id=43, bot=False, roles=[SimpleNamespace(id=30)])
    guild = SimpleNamespace(id=7, owner_id=42, unavailable=False, emojis=[])
    bot.get_guild = lambda _: guild
    interaction = SimpleNamespace(
        guild=guild,
        guild_id=7,
        user=user,
        response=SimpleNamespace(defer=AsyncMock(), send_modal=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    try:
        dashboard = OrganizerDashboard(bot, user.id)
        await dashboard.render()
        assert any(getattr(button, "label", None) == "Вклады" for button in dashboard.children)
        await bot.tree.get_command("с").get_command("вклад").callback(interaction)
        view = interaction.followup.send.await_args.kwargs["view"]
        assert isinstance(view, ContributionCatalog)
        create = next(
            button for button in view.children if getattr(button, "label", None) == "Создать вид"
        )
        await create.callback(interaction)
        form = interaction.response.send_modal.await_args.args[0]
        assert isinstance(form, ContributionEditForm)
        form.name._value = "Актёр"
        form.emoji._value = "🎭"
        await form.on_submit(interaction)
        item_id = view.selected
        edit = next(
            button for button in view.children if getattr(button, "label", None) == "Изменить вид"
        )
        await edit.callback(interaction)
        form = interaction.response.send_modal.await_args.args[0]
        form.name._value = "Маппер"
        form.emoji._value = ":fire:"
        await form.on_submit(interaction)
        row = await bot.db.one("SELECT * FROM contribution_types WHERE id=?", (item_id,))
        assert (row["name"], row["emoji"], row["archived"]) == ("Маппер", "🔥", 0)

        delete = next(
            button for button in view.children if getattr(button, "label", None) == "Архивировать"
        )
        await delete.callback(interaction)
        confirmation = interaction.edit_original_response.await_args.kwargs["view"]
        confirm = next(
            button
            for button in confirmation.children
            if getattr(button, "label", None) == "Подтвердить архивирование"
        )
        user.roles = []
        with pytest.raises(UserError):
            await confirm.callback(interaction)
        user.roles = [SimpleNamespace(id=30)]
        await confirm.callback(interaction)
        row = await bot.db.one("SELECT * FROM contribution_types WHERE id=?", (item_id,))
        assert row["archived"] == 1
        assert view.selected == item_id
        assert not any(getattr(button, "label", None) == "Назначить" for button in view.children)
    finally:
        await bot.close()


async def test_unified_contributions_migration(tmp_path, monkeypatch):
    from eventops.attendance import Attendance
    from eventops.db import Database
    from eventops.domain import Planner
    from eventops.migrations import MIGRATIONS
    from eventops.profiles import Profiles, contribution_reputation

    db = Database(tmp_path / "previous.sqlite")
    with monkeypatch.context() as old:
        for version in list(MIGRATIONS):
            if version >= 40503:
                old.delitem(MIGRATIONS, version)
        await db.open()
    try:
        planner = Planner(db)
        await planner.add_group("Клуб", "MEM", actor=42)
        event = await planner.create_event(
            "Встреча", None, None, "Клуб", None, 42, description="Встреча"
        )
        await planner.edit_event(event, 42, state="done")
        await db.write("INSERT INTO event_credits VALUES(?,88,'mapper',42)", (event,))
        await db.write(
            "INSERT INTO contribution_types(id,name,name_key) VALUES(7,'Маппер','маппер')"
        )
        await db.write("INSERT INTO contribution_grants VALUES(?,88,7,43)", (event,))
        await db.write("INSERT INTO standalone_contributions VALUES(88,NULL,'mapper',42)")
        async with db.transaction() as conn:
            await contribution_reputation(conn, 88, 42, "mapper", event, True, "community_1")
    finally:
        await db.close()
    await db.open()
    try:
        p = Profiles(db, Attendance(db), None)
        assert len(await db.rows("SELECT 1 FROM contribution_types")) == 1
        assert len(await db.rows("SELECT 1 FROM contribution_origins")) == 2
        assert (await p.snapshot(88))["counts"]["mapper"] == 2
        await p.set_contributions(
            event, [88, 89], 7, 42, present=True, reputation_rule="community_1"
        )
        for uid in (88, 89):
            assert (await p.attendance.reputation(uid))["score"] == 75
        await p.set_contributions(event, [88, 89], 7, 42, present=False)
        for uid in (88, 89):
            assert (await p.attendance.reputation(uid))["score"] == 70
        assert (await p.snapshot(88))["counts"]["mapper"] == 1
        assert not await db.rows("PRAGMA foreign_key_check")
    finally:
        await db.close()
