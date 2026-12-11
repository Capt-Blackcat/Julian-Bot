"""Команды конструктора профиля и карточка участника для ADM."""

from typing import Literal
from uuid import uuid4

import discord

from .access import require_home
from .attendance import reputation_text
from .community import postable_channel
from .community_ui import CommunityView, ProfileView, ReputationView, profile_embed, require_staff
from .domain import UserError
from .profile_layout import load_layout, parse_layout, queue_share, save_preset, select_fields
from .profiles import checked_emoji
from .ui import consume_confirmation, escaped


class ConfirmProfile(CommunityView):
    def __init__(self, bot, snapshot, target, kind):
        super().__init__(bot, snapshot["user_id"])
        self.snapshot, self.target, self.kind = snapshot, target, kind
        self.token = uuid4().hex

    @discord.ui.button(label="Поделиться профилем", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        await self.check(interaction)
        if not await consume_confirmation(self, interaction):
            return
        await queue_share(self.bot.community, self.token, self.snapshot, self.kind, self.target)
        await interaction.edit_original_response(
            content="Профиль в очереди.", embed=None, view=None
        )


class PlayerView(CommunityView):
    def __init__(self, bot, actor, member):
        super().__init__(bot, actor, organizer=True)
        self.member = member

    async def render(self):
        from .moderation import member_can_manage

        guild = self.bot.get_guild(self.bot.config.guild_id)
        if not await member_can_manage(self.bot, guild, guild.get_member(self.user_id)):
            self.remove_item(self.moderation)
        estate = await self.bot.roles.attendance.reputation(self.member.id)
        embed = discord.Embed(
            title="Участник", description=f"<@{self.member.id}>\n{reputation_text(estate)}"
        )
        return embed

    @discord.ui.button(label="Модерация", emoji="⚖️")
    async def moderation(self, interaction, button):
        from .moderation_ui import CasePanel, require_mod
        from .ui import replace_view

        await self.check(interaction)
        await require_mod(self.bot, interaction)
        await replace_view(interaction, CasePanel(self.bot, self.user_id, self.member.id))

    @discord.ui.button(label="Неявки и ограничения")
    async def reputation(self, interaction, button):
        await self.check(interaction)
        await interaction.response.defer(ephemeral=True)
        await ReputationView(self.bot, self.user_id, self.member.id).open(interaction)

    @discord.ui.button(label="Профиль и персонажи")
    async def profile(self, interaction, button):
        await self.check(interaction)
        await interaction.response.defer(ephemeral=True)
        snapshot = await self.bot.community.profiles.snapshot(self.member.id)
        panel = ProfileView(self.bot, self.user_id, snapshot)
        panel.organizer = True
        await panel.open(interaction)

    @discord.ui.button(label="Роли")
    async def roles(self, interaction, button):
        await self.check(interaction)
        ids = [r.id for r in self.member.roles if r.id != interaction.guild_id]
        await interaction.response.send_message(
            "Роли участника · " + (" ".join(f"<@&{rid}>" for rid in ids[:40]) or "нет"),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def install_player_panel(bot, org):
    @org.command(name="игрок", description="Профиль и репутация")
    async def player(interaction: discord.Interaction, участник: discord.Member | None = None):
        from .access import organizer
        from .moderation_ui import CasePanel, PlayerCatalog

        require_home(bot, interaction)
        if участник and участник.bot:
            raise UserError("Выбери участника сервера.")
        from .moderation import can_manage

        allowed = await can_manage(bot, interaction)
        if not organizer(bot, interaction) and not allowed:
            raise UserError("Нужна роль организатора или модерации.")
        if участник:
            view = (
                PlayerView(bot, interaction.user.id, участник)
                if organizer(bot, interaction)
                else CasePanel(bot, interaction.user.id, участник.id)
            )
        else:
            view = PlayerCatalog(bot, interaction.user.id, moderation=allowed)
        await interaction.response.defer(ephemeral=True)
        await view.open(interaction)

    @org.command(name="персонаж", description="Персонажи участника")
    async def manage_character(
        interaction: discord.Interaction,
        участник: discord.Member,
        действие: Literal["создать", "изменить", "удалить"],
        имя: str,
        новое_имя: str | None = None,
        тотем: str | None = None,
        биография: str = "",
        причина: str | None = None,
        подтвердить: bool = False,
    ):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        profiles = bot.community.profiles
        if участник.bot:
            raise UserError("Выбери участника сервера.")
        if действие == "удалить":
            if not (подтвердить and причина and причина.strip()):
                raise UserError("Укажи причину и подтверди удаление.")
            await profiles.remove_character(
                участник.id, имя, actor=interaction.user.id, reason=причина
            )
        else:
            if not тотем:
                raise UserError("Укажи тотем персонажа.")
            await profiles.character(
                участник.id,
                новое_имя or имя,
                await checked_emoji(тотем, interaction.guild, bot),
                биография,
                edit=имя if действие == "изменить" else None,
                actor=interaction.user.id,
            )
        await interaction.followup.send("Персонажи обновлены.", ephemeral=True)

    @org.get_command("ачивка").command(name="править", description="Изменить или снять ачивку")
    async def manage_achievement(
        interaction: discord.Interaction,
        действие: Literal["изменить", "архивировать", "снять"],
        ачивка: int,
        название: str | None = None,
        эмодзи: str | None = None,
        участник: discord.Member | None = None,
        причина: str | None = None,
        подтвердить: bool = False,
    ):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        p = bot.community.profiles
        if действие in ("архивировать", "снять") and not подтвердить:
            raise UserError("Подтверди действие.")
        if действие == "снять":
            if not участник or not причина:
                raise UserError("Укажи участника и причину.")
            await p.revoke_achievement(ачивка, участник.id, interaction.user.id, причина)
        else:
            old = await bot.db.one(
                "SELECT name,emoji FROM achievements WHERE id=? AND archived=0", (ачивка,)
            )
            if not old:
                raise UserError("Ачивка недоступна.")
            await p.achievement(
                название or old["name"],
                await checked_emoji(эмодзи, interaction.guild, bot) if эмодзи else old["emoji"],
                interaction.user.id,
                achievement_id=ачивка,
                archived=действие == "архивировать",
            )
        await interaction.followup.send("Ачивки обновлены.", ephemeral=True)

    @org.command(name="вклад", description="Виды и учёт вклада")
    async def contribution(
        interaction: discord.Interaction,
        действие: Literal[
            "список", "создать", "изменить", "архивировать", "назначить", "снять"
        ] = "список",
        тип: int | None = None,
        название: str | None = None,
        эмодзи: str | None = None,
        событие: int | None = None,
        участник: discord.Member | None = None,
        подтвердить: bool = False,
    ):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        p = bot.community.profiles
        if действие == "список":
            from .dashboard import ContributionCatalog, OrganizerDashboard

            panel = ContributionCatalog(OrganizerDashboard(bot, interaction.user.id))
            await interaction.followup.send(embed=await panel.render(), view=panel, ephemeral=True)
            return
        elif действие in ("назначить", "снять"):
            if not (тип and событие and участник and not участник.bot):
                raise UserError("Выбери тип, событие и участника.")
            await p.set_contribution(
                событие, участник.id, тип, interaction.user.id, present=действие == "назначить"
            )
            content = "Назначения обновлены."
        else:
            archived = действие == "архивировать"
            if archived and not подтвердить:
                raise UserError("Подтверди архивирование.")
            before = (
                await bot.db.one(
                    "SELECT name,emoji FROM contribution_types WHERE id=? AND archived=0", (тип,)
                )
                if тип
                else None
            )
            if действие != "создать" and not before:
                raise UserError("Выбери существующий вид вклада через /с вклад.")
            name = название or (before or {}).get("name")
            if not name:
                raise UserError("Укажи название типа вклада.")
            icon = (
                await checked_emoji(эмодзи, interaction.guild, bot)
                if эмодзи
                else (before or {}).get("emoji", "")
            )
            result = await p.set_contribution_type(
                name, icon, interaction.user.id, type_id=тип, archived=archived
            )
            content = f"Тип вклада #{result} сохранён."
        await interaction.followup.send(content[:1950], ephemeral=True)


def install_profile_constructor(bot, group):
    @group.command(name="конструктор", description="Настроить поля профиля и сохранить пресет")
    async def builder(
        interaction: discord.Interaction,
        разделы: str | None = None,
        пресет: str | None = None,
        сохранить: bool = False,
        заменить: bool = False,
        удалить: bool = False,
    ):
        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        user = interaction.user.id
        if удалить:
            if not пресет:
                raise UserError("Укажи удаляемый пресет.")
            await save_preset(bot.db, user, пресет, [], delete=True)
            await interaction.followup.send("Пресет удалён.", ephemeral=True)
            return
        if разделы is None and not пресет:
            saved = await bot.db.rows(
                "SELECT name FROM profile_presets WHERE user_id=? ORDER BY name_key", (user,)
            )
            fields = "репутация, статистика, персонажи, события, ачивки, звёзды"
            text = (
                f"Разделы через запятую в нужном порядке · {fields}. "
                "После названия раздела можно указать ID элементов."
            )
            if saved:
                text += "\nПресеты · " + ", ".join(escaped(r["name"]) for r in saved)
            if сохранить:
                raise UserError("Укажи название пресета.")
            await interaction.followup.send(text, ephemeral=True)
            return
        layout = (
            parse_layout(разделы)
            if разделы is not None
            else await load_layout(bot.db, user, пресет)
        )
        if сохранить:
            if not пресет:
                raise UserError("Укажи название пресета.")
            await save_preset(bot.db, user, пресет, layout, replace=заменить)
        snapshot = select_fields(await bot.community.profiles.snapshot(user), layout)
        await ProfileView(bot, user, snapshot).open(interaction)

    @group.command(name="поделиться", description="Отправить выбранный профиль в канал или в ЛС")
    async def share(
        interaction: discord.Interaction,
        пресет: str | None = None,
        разделы: str | None = None,
        участник: discord.Member | None = None,
    ):
        require_home(bot, interaction)
        user = interaction.user
        if участник and участник.bot:
            raise UserError("Выбери участника сервера.")
        if участник is None and not postable_channel(interaction.channel, user, sending=True):
            raise UserError("Открой команду в канале, где можешь писать.")
        await interaction.response.defer(ephemeral=True)
        layout = (
            parse_layout(разделы)
            if разделы is not None
            else await load_layout(bot.db, user.id, пресет)
        )
        if not layout:
            raise UserError("Выбери разделы или сохранённый пресет.")
        snapshot = select_fields(await bot.community.profiles.snapshot(user.id), layout)
        kind, target = ("dm", участник.id) if участник else ("channel", interaction.channel_id)
        where = f"<@{target}>" if kind == "dm" else f"<#{target}>"
        await interaction.followup.send(
            f"Получатель · {where}",
            embed=profile_embed(snapshot),
            view=ConfirmProfile(bot, snapshot, target, kind),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
