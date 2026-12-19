"""Команды конструктора профиля и карточка участника для ADM."""

from typing import Literal
from uuid import uuid4

import discord

from .access import require_home
from .attendance import reputation_text
from .community import postable_channel
from .community_ui import CommunityView, ProfileView, profile_embed, require_staff
from .domain import UserError
from .profile_layout import load_layout, parse_layout, queue_share, save_preset, select_fields
from .profiles import checked_emoji
from .ui import consume_confirmation, escaped


class ConfirmProfile(CommunityView):
    def __init__(self, bot, snapshot, target, kind):
        super().__init__(bot, snapshot["user_id"])
        self.snapshot, self.target, self.kind = snapshot, target, kind
        self.token = uuid4().hex

    async def render(self):
        for item in list(self.children):
            if item.row == 3:
                self.remove_item(item)
        return profile_embed(self.snapshot, self)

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
        estate = await self.bot.roles.attendance.reputation(self.member.id)
        embed = discord.Embed(
            title="Участник", description=f"<@{self.member.id}>\n{reputation_text(estate)}"
        )
        return embed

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
    @org.command(name="плохие_дети", description="Список плохих детей")
    async def moderation(interaction: discord.Interaction, участник: discord.Member | None = None):
        from .access import organizer
        from .moderation import can_manage
        from .moderation_ui import AttendanceTools, CasePanel, PlayerCatalog

        require_home(bot, interaction)
        if участник and участник.bot:
            raise UserError("Выбери участника сервера.")
        allowed = await can_manage(bot, interaction)
        if not allowed and not organizer(bot, interaction):
            raise UserError("Нужны полномочия модерации или организатора.")
        catalog = PlayerCatalog(bot, interaction.user.id, moderation=allowed)
        view = catalog
        if участник:
            view = (
                CasePanel(bot, interaction.user.id, участник.id, catalog=catalog)
                if allowed
                else AttendanceTools(catalog, участник.id)
            )
        await interaction.response.defer(ephemeral=True)
        await view.open(interaction)

    async def reputation_card(interaction: discord.Interaction, member: discord.Member):
        await moderation.callback(interaction, member)

    if hasattr(bot, "tree"):
        bot.tree.add_command(
            discord.app_commands.ContextMenu(name="Репутация", callback=reputation_card)
        )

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

    @org.command(name="вклад", description="Управление вкладом")
    async def contribution(interaction: discord.Interaction):
        from .dashboard import ContributionCatalog, OrganizerDashboard

        require_home(bot, interaction)
        await require_staff(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        panel = ContributionCatalog(OrganizerDashboard(bot, interaction.user.id))
        await interaction.followup.send(embed=await panel.render(), view=panel, ephemeral=True)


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
            if разделы is not None or пресет:
                raise UserError("Выбери разделы или сохранённый пресет.")
            from .profile_layout import DEFAULT_SECTIONS

            layout = [(section, []) for section in DEFAULT_SECTIONS]
        snapshot = select_fields(await bot.community.profiles.snapshot(user.id), layout)
        kind, target = ("dm", участник.id) if участник else ("channel", interaction.channel_id)
        where = f"<@{target}>" if kind == "dm" else f"<#{target}>"
        confirm = ConfirmProfile(bot, snapshot, target, kind)
        await interaction.followup.send(
            f"Получатель · {where}",
            embed=await confirm.render(),
            view=confirm,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
