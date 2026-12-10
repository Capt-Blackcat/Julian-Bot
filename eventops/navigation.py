"""Search for commands or settings using words from the user's task."""

import re

import discord

from .ui import error_reply

STOP_WORDS = {
    "а",
    "в",
    "где",
    "для",
    "и",
    "из",
    "как",
    "на",
    "найти",
    "настроить",
    "о",
    "по",
    "с",
    "у",
    "что",
}


def search_words(text):
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))


def matches_intent(query, *labels):
    words = search_words(query)
    terms = [word for word in words if word not in STOP_WORDS] or words
    index = search_words(" ".join(labels))
    return bool(terms) and all(any(word.startswith(term) for word in index) for term in terms)


class NavigationSearch(discord.ui.Modal):
    def __init__(self, title, placeholder, on_query):
        super().__init__(title=title, timeout=300)
        self.on_query = on_query
        self.query = discord.ui.TextInput(
            label="Что найти?", max_length=80, placeholder=placeholder
        )
        self.add_item(self.query)

    async def on_submit(self, interaction):
        await self.on_query(interaction, str(self.query).strip())

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)
