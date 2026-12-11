"""Правила доступа одного сервера Julian."""

import discord

from .domain import UserError


async def verified_member(guild, user_id):
    try:
        member = await guild.fetch_member(user_id)
    except discord.NotFound:
        return None
    return None if member.bot else member


def staff(guild, member, organizer_role_id):
    if not organizer_role_id:
        return member.id == guild.owner_id
    return organizer_role_id != guild.id and any(
        role.id == organizer_role_id for role in member.roles
    )


def require_home(bot, interaction):
    if not interaction.guild or interaction.guild_id != bot.config.guild_id:
        raise UserError("Команда доступна на настроенном сервере Julian.")


def require_owner(bot, interaction):
    require_home(bot, interaction)
    if interaction.user.id != interaction.guild.owner_id:
        raise UserError("Эта команда доступна только владельцу сервера Discord.")
    if bot.config.organizer_role_id and not organizer(bot, interaction):
        raise UserError("Для этого действия владельцу также нужна назначенная роль организатора.")


def organizer(bot, interaction):
    return (
        interaction.guild is not None
        and interaction.guild_id == bot.config.guild_id
        and isinstance(interaction.user, discord.Member)
        and interaction.user.bot is not True
        and staff(interaction.guild, interaction.user, bot.config.organizer_role_id)
    )


def unsafe_permissions(permissions):
    flags = (
        "administrator",
        "manage_roles",
        "manage_guild",
        "manage_channels",
        "manage_webhooks",
        "ban_members",
        "kick_members",
        "moderate_members",
        "manage_messages",
        "mention_everyone",
        "manage_events",
        "manage_threads",
        "manage_guild_expressions",
        "manage_nicknames",
        "view_audit_log",
        "manage_guild_events",
    )
    return any(getattr(permissions, flag, False) is True for flag in flags)


def staff_channel(guild, channel, organizer_role_id=None):
    """Discord's effective @everyone visibility includes category inheritance."""
    return (
        isinstance(channel, discord.TextChannel)
        and not channel.permissions_for(guild.default_role).view_channel
    )


def curator(guild, member, role_id, user_id):
    return bool(
        guild
        and member
        and member.bot is not True
        and (
            member.id in (guild.owner_id, user_id)
            or role_id not in (None, guild.id)
            and any(r.id == role_id for r in member.roles)
        )
    )


def can_setup(bot, member, guild=None):
    if not isinstance(member, discord.Member):
        return False
    if guild is None:
        guild = bot.get_guild(bot.config.guild_id)
    return curator(
        guild,
        member,
        getattr(bot.config, "setup_role_id", None),
        getattr(bot.config, "curator_user_id", None),
    )


def require_setup(bot, interaction):
    require_home(bot, interaction)
    if not can_setup(bot, interaction.user, interaction.guild):
        raise UserError("Нужны полномочия «Куратор Julian».")
