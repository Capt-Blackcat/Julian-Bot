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
