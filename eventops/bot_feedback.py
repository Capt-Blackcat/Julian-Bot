"""Personal feedback about Julian, separate from event reviews."""

import discord
from discord import app_commands

from .access import verified_member
from .domain import UserError, clean_entry

DM_HINT = "-# О работе Julian — /отзыв лс"


def dm_text(content=None):
    return f"{content}\n{DM_HINT}" if content else DM_HINT


def interaction_text(interaction, content=None):
    return dm_text(content) if getattr(interaction, "guild_id", 0) is None else content


def feedback_command(bot):
    from .notifications import destination

    group = app_commands.Group(
        name="отзыв",
        description="Отзыв о работе Julian",
        allowed_contexts=app_commands.AppCommandContext(
            guild=False, dm_channel=True, private_channel=False
        ),
        allowed_installs=app_commands.AppInstallationType(guild=True, user=False),
    )

    @group.command(name="лс", description="Отправить отзыв о Julian на сервер")
    @app_commands.describe(текст="Что удобно, что стоит исправить?")
    async def submit(interaction: discord.Interaction, текст: app_commands.Range[str, 1, 1600]):
        if interaction.guild_id is not None:
            raise UserError("Открой личные сообщения с Julian.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = bot.get_guild(bot.config.guild_id)
        if not guild or not await verified_member(guild, interaction.user.id):
            raise UserError("Отзыв доступен участникам сервера Julian.")
        message = clean_entry(текст, 1600, "Текст отзыва")
        row = await bot.db.one("SELECT bot_feedback_channel FROM instance WHERE id=1")
        if not row or not row["bot_feedback_channel"]:
            raise UserError("Канал для отзывов о Julian пока не настроен.")
        try:
            channel, _ = destination(guild, row["bot_feedback_channel"])
            await channel.send(
                f"**Отзыв о Julian** · <@{interaction.user.id}>\n{message}",
                allowed_mentions=discord.AllowedMentions.none(),
                suppress_embeds=True,
                nonce=interaction.id,
            )
        except (discord.Forbidden, discord.NotFound, UserError) as exc:
            raise UserError(
                "Не удалось доставить отзыв. Попроси куратора проверить канал."
            ) from exc
        await interaction.edit_original_response(content=dm_text("Спасибо! Отзыв отправлен."))

    return group
