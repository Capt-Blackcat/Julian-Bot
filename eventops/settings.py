"""Первичная настройка экземпляра и доступ к ней."""

import json
from dataclasses import replace

import discord

from .access import require_setup, unsafe_permissions
from .domain import UserError, record_change
from .timezones import timezone
from .ui import SafeView, consume_confirmation

COVER_LIMIT = 8 * 1024 * 1024
SETTING_KEYS = {
    "welcome_text",
    "support_forum_id",
    "support_roles",
    "denied_channel_id",
    "organizer_role_id",
    "event_role_id",
    "timezone",
    "voice_channel_id",
    "restriction_role_id",
    "publication_role_id",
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
    setup_id = values.get("setup_role_id")
    if setup_id:
        curator = guild.get_role(setup_id)
        if not curator or curator.is_default() or curator.managed or setup_id == event_id:
            raise UserError("Для куратора выберите обычную роль, отдельную от роли участия.")
    if organizer_id:
        organizer_role = guild.get_role(organizer_id)
        if not organizer_role or organizer_role.is_default() or organizer_role.managed:
            raise UserError("Для администратора ADM нужна отдельная обычная роль сервера.")
    if event_id:
        role = guild.get_role(event_id)
        if not role or role.is_default() or role.managed or role.id == organizer_id:
            raise UserError("Выбери отдельную роль участников события.")
        if unsafe_permissions(role.permissions) or role >= guild.me.top_role:
            raise UserError("Роль участия должна быть ниже Julian и без служебных разрешений.")
        if not guild.me.guild_permissions.manage_roles:
            raise UserError("Для выдачи ролей Julian нужно право «Управлять ролями».")
    if values["timezone"]:
        try:
            values["timezone"] = timezone(values["timezone"]).key
        except ValueError as exc:
            raise UserError(str(exc)) from exc
    if values["voice_channel_id"]:
        channel = guild.get_channel(values["voice_channel_id"])
        if (
            not isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
            or not channel.permissions_for(guild.me).view_channel
        ):
            raise UserError("Выбери голосовой канал, доступный Julian.")


async def load_settings(bot):
    values = await bot.db.one(
        "SELECT organizer_role_id,event_role_id,timezone,voice_channel_id,revision,"
        "restriction_role_id,setup_role_id,curator_user_id FROM instance WHERE id=1"
    )
    bot.config = replace(
        bot.config,
        organizer_role_id=values["organizer_role_id"] or bot.config.organizer_role_id,
        event_role_id=values["event_role_id"] or bot.config.event_role_id,
        timezone=timezone(values["timezone"]) if values["timezone"] else bot.config.timezone,
        voice_channel_id=values["voice_channel_id"],
        setup_role_id=values["setup_role_id"],
        curator_user_id=values["curator_user_id"],
    )
    bot.community.profiles.timezone = bot.config.timezone
    return values


def format_settings(values):
    return "\n".join(
        (
            "Куратор Julian · "
            + (
                " · ".join(
                    mention
                    for mention in (
                        f"<@&{values['setup_role_id']}>" if values.get("setup_role_id") else "",
                        f"<@{values['curator_user_id']}>" if values.get("curator_user_id") else "",
                    )
                    if mention
                )
                or "владелец сервера"
            ),
            "Администратор сервера (ADM) · "
            + (
                f"<@&{values['organizer_role_id']}>"
                if values["organizer_role_id"]
                else "владелец сервера"
            ),
            "Роль участника события · "
            + (f"<@&{values['event_role_id']}>" if values["event_role_id"] else "не выбрана"),
            f"Часовой пояс · {values['timezone']}",
            "Голосовой канал или трибуна · "
            + (f"<#{values['voice_channel_id']}>" if values["voice_channel_id"] else "не выбран"),
        )
    )


async def save_settings(bot, guild, actor, revision, updates):
    if not updates or set(updates) - SETTING_KEYS:
        raise ValueError("Invalid settings")
    async with bot.db.transaction() as conn:
        current = dict((await conn.execute_fetchall("SELECT * FROM instance WHERE id=1"))[0])
        if current["revision"] != revision:
            raise UserError("Настройки изменились. Открой /с джул ещё раз.")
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
            or restriction == effective["setup_role_id"]
        ):
            raise UserError("Для ограничения нужна отдельная роль.")
        publication = effective.get("publication_role_id")
        if publication and publication in (effective["event_role_id"], restriction):
            raise UserError("Для публикаций нужна роль, отдельная от участия и ограничения.")
        if "publication_role_id" in updates and publication:
            role = guild.get_role(publication)
            if (
                not role
                or role.is_default()
                or role.managed
                or await conn.execute_fetchall(
                    "SELECT role_id FROM managed_roles WHERE role_id=? "
                    "UNION SELECT role_id FROM factions WHERE role_id=?",
                    (publication, publication),
                )
            ):
                raise UserError("Выбери обычную роль, которую Julian не выдаёт участникам.")
        for key in ("event_role_id", "restriction_role_id"):
            if updates.get(key) and (
                updates[key] in json.loads(current["moderation_roles"])
                or updates[key] in json.loads(current["support_roles"])
                or updates[key] == current["setup_role_id"]
                or await conn.execute_fetchall(
                    "SELECT 1 FROM role_guard WHERE role_id=?", (updates[key],)
                )
            ):
                raise UserError("Эта роль зарезервирована для аварийного управления.")
        if "restriction_role_id" in updates:
            bot.community.restriction_role(
                guild,
                restriction,
                reserved=(effective["event_role_id"], effective["organizer_role_id"]),
            )
        reserved = (
            effective["organizer_role_id"],
            effective["event_role_id"],
            restriction,
            effective["setup_role_id"],
        )
        if await conn.execute_fetchall(
            "SELECT 1 FROM factions WHERE role_id IN (?,?,?,?)", reserved
        ):
            raise UserError("Для системных настроек нужна роль, отдельная от роли фракции.")
        if "support_roles" in updates:
            ids = set(json.loads(updates["support_roles"]))
            reserved = await conn.execute_fetchall(
                "SELECT role_id FROM managed_roles UNION SELECT role_id FROM factions"
            )
            if ids.intersection(
                {effective["event_role_id"], restriction, *(r[0] for r in reserved)}
            ):
                raise UserError("Julian не должен сам выдавать роли поддержки.")
        validate_settings(guild, effective)
        fields = ", ".join(f"{key}=?" for key in updates)
        await conn.execute(
            f"UPDATE instance SET {fields},revision=revision+1 WHERE id=1",
            tuple(effective[key] for key in updates),
        )
        detail = {k: {"was": current[k], "now": effective[k]} for k in updates}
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
    if "support_roles" in updates or "publication_role_id" in updates:
        from .role_guard import refresh_protection

        await refresh_protection(bot)
    bot.roles.requested = True


class SetupConfirmation(SafeView):
    def __init__(self, bot, actor, revision, updates):
        super().__init__(bot, actor, private=False)
        self.revision = revision
        self.updates = updates

    @discord.ui.button(label="Сохранить настройки", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        require_setup(self.bot, interaction)
        if interaction.user.id != self.user_id:
            raise UserError("Открой собственную настройку.")
        if not await consume_confirmation(self, interaction):
            return
        await save_settings(self.bot, interaction.guild, self.user_id, self.revision, self.updates)
        await interaction.edit_original_response(
            content="Настройки сохранены.", view=None, embed=None
        )


def install_setup(bot, org):
    @org.command(name="джул", description="Мастер настройки Julian")
    async def setup(
        interaction: discord.Interaction,
        организаторы: discord.Role | None = None,
        ивентовая_роль: discord.Role | None = None,
        часовой_пояс: str | None = None,
        голосовой: discord.VoiceChannel | discord.StageChannel | None = None,
    ):
        require_setup(bot, interaction)
        updates = {
            k: v
            for k, v in (
                ("organizer_role_id", организаторы.id if организаторы else None),
                ("event_role_id", ивентовая_роль.id if ивентовая_роль else None),
                ("timezone", часовой_пояс),
                ("voice_channel_id", голосовой.id if голосовой else None),
            )
            if v is not None
        }
        await interaction.response.defer(ephemeral=True)
        current = await load_settings(bot)
        require_setup(bot, interaction)
        current.update(
            organizer_role_id=bot.config.organizer_role_id,
            event_role_id=bot.config.event_role_id,
            timezone=str(bot.config.timezone),
        )
        values = current | updates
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

            require_setup(bot, interaction)
            view = SetupWizard(bot, interaction.user.id)
            await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)
