from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from eventops.domain import UserError
from eventops.profiles import checked_emoji


class Emoji:
    def __init__(self, emoji_id, name, *, animated=False, available=True):
        self.id = emoji_id
        self.name = name
        self.animated = animated
        self.available = available

    def __str__(self):
        return f"<{'a' if self.animated else ''}:{self.name}:{self.id}>"


LOCAL = Emoji(123456789012345678, "guild_fox", animated=True)
APP = Emoji(223456789012345678, "julian")
FOREIGN = 323456789012345678


@pytest.fixture
def sources():
    guild = SimpleNamespace(emojis=[LOCAL])

    async def fetch(emoji_id):
        if emoji_id == APP.id:
            return APP
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Emoji")

    bot = SimpleNamespace(
        fetch_application_emoji=AsyncMock(side_effect=fetch),
        fetch_application_emojis=AsyncMock(return_value=[APP]),
    )
    return guild, bot


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("🔥", "🔥"),
        ("❤️", "❤️"),
        ("↔️", "↔️"),
        ("👩‍💻", "👩‍💻"),
        ("🇳🇱", "🇳🇱"),
        ("1️⃣", "1️⃣"),
        (":fire:", "🔥"),
        ("[🔥](https://discord.com/assets/example.svg)", "🔥"),
    ],
)
async def test_unicode_and_aliases_do_not_request_discord(sources, value, expected):
    guild, bot = sources
    assert await checked_emoji(value, guild, bot) == expected
    bot.fetch_application_emoji.assert_not_awaited()
    bot.fetch_application_emojis.assert_not_awaited()


async def test_local_and_application_emojis(sources):
    guild, bot = sources
    for value in (
        str(LOCAL),
        ":guild_fox:",
        "guild_fox",
        str(LOCAL.id),
        f"[:guild_fox:](https://cdn.discordapp.com/emojis/{LOCAL.id}.webp?size=64)",
        f"https://cdn.discordapp.com/emojis/{LOCAL.id}.gif?size=128&quality=lossless",
    ):
        assert await checked_emoji(value, guild, bot) == str(LOCAL)
    bot.fetch_application_emoji.assert_not_awaited()
    bot.fetch_application_emojis.assert_not_awaited()
    assert await checked_emoji(str(APP), guild, bot) == str(APP)
    assert await checked_emoji(":julian:", guild, bot) == str(APP)


@pytest.mark.parametrize(
    "value",
    [
        f"<:foreign:{FOREIGN}>",
        f"https://cdn.discordapp.com/emojis/{FOREIGN}.png",
        f"<a:guild_fox:{FOREIGN}>",
        ":unknown_custom:",
        "hello",
        "https://example.com/image.png",
        "@everyone",
    ],
)
async def test_foreign_emojis_and_non_emojis_are_rejected(sources, value):
    guild, bot = sources
    with pytest.raises(UserError):
        await checked_emoji(value, guild, bot)
