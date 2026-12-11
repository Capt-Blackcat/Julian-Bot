"""Shared hints for Discord direct messages."""

DM_HINT = "-# Поддержка — напиши мне в ЛС"


def dm_text(content=None):
    return f"{content}\n{DM_HINT}" if content else DM_HINT


def interaction_text(interaction, content=None):
    return dm_text(content) if getattr(interaction, "guild_id", 0) is None else content
