"""Check the guild command payload at the discord.py HTTP boundary, without connecting."""

from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import discord

from eventops.bot import EventBot
from eventops.config import Config


def command_size(node):
    # Discord counts the longest translation (including the default) separately per field.
    # https://docs.discord.com/developers/interactions/application-commands#slash-commands
    size = 0
    for field in ("name", "description", "value"):
        translations = node.get(f"{field}_localizations") or {}
        size += max(len(str(value)) for value in (node.get(field, ""), *translations.values()))
    for field in ("options", "choices"):
        size += sum(command_size(item) for item in node.get(field, ()))
    return size


def test_size_includes_nested_choice_and_longest_localization_per_field():
    payload = {
        "name": "a",
        "name_localizations": {"de": "abcd"},
        "description": "abc",
        "description_localizations": {"de": "a", "fr": "abcdef"},
        "options": [
            {
                "name": "b",
                "options": [
                    {
                        "name": "c",
                        "choices": [
                            {"name": "d", "name_localizations": {"fr": "ef"}, "value": 123}
                        ],
                    }
                ],
            }
        ],
    }
    assert command_size(payload) == 4 + 6 + 1 + 1 + 2 + 3


async def test_all_guild_slash_commands_fit_discord_limit(tmp_path, monkeypatch):
    guild = discord.Object(id=7)
    bot = EventBot(Config("fake", guild.id, 0, 0, ZoneInfo("UTC"), tmp_path / "test.db"))
    upsert = AsyncMock(return_value=[])
    monkeypatch.setattr(bot._connection, "application_id", 1)
    monkeypatch.setattr(bot.http, "bulk_upsert_guild_commands", upsert)
    global_upsert = AsyncMock(return_value=[])
    monkeypatch.setattr(bot.http, "bulk_upsert_global_commands", global_upsert)
    try:
        await bot.sync_commands()
        upsert.assert_awaited_once()
        definitions = upsert.await_args.kwargs["payload"]
        assert all(cmd["name"] != "отзыв" for cmd in definitions)
        menu = next(cmd for cmd in definitions if cmd["name"] == "Редактировать пост")
        assert menu["type"] == discord.AppCommandType.message.value
        assert menu["default_member_permissions"] == 0
        global_upsert.assert_awaited_once()
        (dm_command,) = global_upsert.await_args.kwargs["payload"]
        assert dm_command["name"] == "отзыв" and dm_command["contexts"] == [1]
        assert dm_command["integration_types"] == [0]
        assert [sub["name"] for sub in dm_command["options"]] == ["лс"]
        assert bot.tree.get_command("с", guild=guild) is not None
        definitions = [*definitions, dm_command]
        sizes = {cmd["name"]: command_size(cmd) for cmd in definitions if cmd["type"] == 1}
        assert "с" in sizes and "орг" not in sizes
        for name, size in sizes.items():
            limit = 6500 if name == "с" else 8000
            assert size <= limit, f"/{name} uses {size} of {limit} characters"
    finally:
        await bot.close()
