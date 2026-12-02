"""Первичная настройка экземпляра и сохранение выбранных владельцем значений."""

from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord

from .access import require_owner, unsafe_permissions
from .domain import UserError, record_change
from .ui import SafeView

COVER_LIMIT = 8 * 1024 * 1024
SETTING_KEYS = {
    "organizer_role_id",
    "event_role_id",
    "timezone",
    "default_time",
    "voice_channel_id",
    "cover",
    "restriction_role_id",
}


async def read_cover(attachment):
    if not 0 < attachment.size <= COVER_LIMIT:
        raise UserError("Обложка должна занимать до 8 МиБ.")
    data = await attachment.read()
    if not 0 < len(data) <= COVER_LIMIT or not (
        data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a"))
        or data.startswith(b"RIFF")
        and data[8:12] == b"WEBP"
    ):
        raise UserError("Для обложки выбери PNG, JPEG, GIF или WebP.")
    return data


def validate_settings(guild, values):
    organizer_id = values["organizer_role_id"]
    event_id = values["event_role_id"]
    if organizer_id:
        organizer_role = guild.get_role(organizer_id)
        if not organizer_role or organizer_role.is_default() or organizer_role.managed:
            raise UserError("Для организаторов нужна отдельная обычная роль сервера.")
    if event_id:
        role = guild.get_role(event_id)
        if not role or role.is_default() or role.managed or role.id == organizer_id:
            raise UserError("Выбери отдельную роль участников события.")
        if unsafe_permissions(role.permissions) or role >= guild.me.top_role:
            raise UserError("Ивентовая роль должна быть ниже Julian и без служебных разрешений.")
        if not guild.me.guild_permissions.manage_roles:
            raise UserError("Для выдачи ролей Julian нужно право «Управлять ролями».")
    if values["timezone"]:
        try:
            ZoneInfo(values["timezone"])
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise UserError("Укажи часовой пояс IANA, например Europe/Moscow или UTC.") from exc
    if values["default_time"]:
        try:
            clock = datetime.strptime(values["default_time"], "%H:%M")
        except ValueError as exc:
            raise UserError("Укажи время в формате ЧЧ:ММ.") from exc
        values["default_time"] = clock.strftime("%H:%M")
    if values["voice_channel_id"]:
        channel = guild.get_channel(values["voice_channel_id"])
        if (
            not isinstance(channel, discord.VoiceChannel)
            or not channel.permissions_for(guild.me).view_channel
        ):
            raise UserError("Выбери голосовой канал, доступный Julian.")


async def load_settings(bot):
    values = await bot.db.one(
        "SELECT organizer_role_id,event_role_id,timezone,default_time,voice_channel_id,revision,"
        "restriction_role_id,"
        "length(cover) AS cover_bytes FROM instance WHERE id=1"
    )
    bot.config = replace(
        bot.config,
        organizer_role_id=values["organizer_role_id"] or bot.config.organizer_role_id,
        event_role_id=values["event_role_id"] or bot.config.event_role_id,
        timezone=ZoneInfo(values["timezone"]) if values["timezone"] else bot.config.timezone,
        default_time=values["default_time"],
        voice_channel_id=values["voice_channel_id"],
    )
    bot.community.profiles.timezone = bot.config.timezone
    return values


def format_settings(values):
    return "\n".join(
        (
            "Организаторы · "
            + (
                f"<@&{values['organizer_role_id']}>"
                if values["organizer_role_id"]
                else "владелец и администраторы"
            ),
            "Роль участника события · "
            + (f"<@&{values['event_role_id']}>" if values["event_role_id"] else "не выбрана"),
            f"Часовой пояс · {values['timezone']}",
            "Время по умолчанию · " + (values["default_time"] or "не задано"),
            "Голосовой канал · "
            + (f"<#{values['voice_channel_id']}>" if values["voice_channel_id"] else "не выбран"),
            "Обложка · " + ("сохранена" if values["cover_bytes"] else "не выбрана"),
        )
    )


async def save_settings(bot, guild, actor, revision, updates):
    if not updates or set(updates) - SETTING_KEYS:
        raise ValueError("Invalid settings")
    async with bot.db.transaction() as conn:
        current = dict((await conn.execute_fetchall("SELECT * FROM instance WHERE id=1"))[0])
        if current["revision"] != revision:
            raise UserError("Настройки изменились. Открой /адм джул ещё раз.")
        effective = current | updates
        effective["organizer_role_id"] = (
            effective["organizer_role_id"] or bot.config.organizer_role_id
        )
        effective["event_role_id"] = effective["event_role_id"] or bot.config.event_role_id
        restriction = effective["restriction_role_id"]
        if restriction is None:
            legacy = await conn.execute_fetchall("SELECT restriction_role FROM settings WHERE id=1")
            restriction = legacy[0][0] if legacy else None
        if restriction and (
            restriction == effective["event_role_id"]
            or restriction == effective["organizer_role_id"]
        ):
            raise UserError("Для ограничения нужна отдельная роль.")
        if "restriction_role_id" in updates:
            bot.community.restriction_role(
                guild,
                restriction,
                reserved=(effective["event_role_id"], effective["organizer_role_id"]),
            )
        validate_settings(guild, effective)
        fields = ", ".join(f"{key}=?" for key in updates)
        await conn.execute(
            f"UPDATE instance SET {fields},revision=revision+1 WHERE id=1",
            tuple(effective[key] for key in updates),
        )
        detail = {k: {"was": current[k], "now": effective[k]} for k in updates if k != "cover"}
        if "cover" in updates:
            detail["cover_bytes"] = len(updates["cover"])
        await record_change(
            conn,
            actor,
            "settings",
            "settings.edit",
            "guild",
            guild.id,
            detail,
        )
    await load_settings(bot)
    bot.roles.requested = True


class SetupConfirmation(SafeView):
    def __init__(self, bot, actor, revision, updates):
        super().__init__(bot, actor)
        self.revision = revision
        self.updates = updates

    @discord.ui.button(label="Сохранить настройки", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        require_owner(self.bot, interaction)
        if interaction.user.id != self.user_id:
            raise UserError("Открой собственную настройку.")
        await interaction.response.defer()
        await save_settings(self.bot, interaction.guild, self.user_id, self.revision, self.updates)
        self.stop()
        await interaction.edit_original_response(
            content="Настройки сохранены.", view=None, embed=None
        )


def install_setup(bot, org):
    @org.command(
        name="джул", description="Посмотреть настройки или открыть мастер настройки сервера"
    )
    async def setup(
        interaction: discord.Interaction,
        организаторы: discord.Role | None = None,
        ивентовая_роль: discord.Role | None = None,
        часовой_пояс: str | None = None,
        время: str | None = None,
        голосовой: discord.VoiceChannel | None = None,
        обложка: discord.Attachment | None = None,
    ):
        from .ui import require_organizer

        require_organizer(bot, interaction)
        updates = {
            k: v
            for k, v in (
                ("organizer_role_id", организаторы.id if организаторы else None),
                ("event_role_id", ивентовая_роль.id if ивентовая_роль else None),
                ("timezone", часовой_пояс),
                ("default_time", время),
                ("voice_channel_id", голосовой.id if голосовой else None),
            )
            if v is not None
        }
        if updates or обложка:
            require_owner(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        if обложка:
            updates["cover"] = await read_cover(обложка)
        current = await load_settings(bot)
        current.update(
            organizer_role_id=bot.config.organizer_role_id,
            event_role_id=bot.config.event_role_id,
            timezone=str(bot.config.timezone),
        )
        values = current | updates
        if обложка:
            values["cover_bytes"] = len(updates["cover"])
        if updates:
            validate_settings(interaction.guild, values)
        content = format_settings(values)
        if updates:
            view = SetupConfirmation(bot, interaction.user.id, current["revision"], updates)
            await interaction.followup.send(
                "Сохранить эти настройки?\n" + content, view=view, ephemeral=True
            )
        else:
            from .setup_wizard import SetupWizard

            if interaction.user.id == interaction.guild.owner_id:
                view = SetupWizard(bot, interaction.user.id)
                await interaction.followup.send(
                    embed=await view.render(), view=view, ephemeral=True
                )
            else:
                await interaction.followup.send(
                    content + "\nМастер доступен владельцу сервера.", ephemeral=True
                )
