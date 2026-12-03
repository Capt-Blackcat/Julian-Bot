"""Participant-facing faction commands and invitation inbox."""

import discord
from discord import app_commands

from .access import require_home
from .community_ui import CommunityView, Form
from .domain import UserError
from .factions import RANKS, change, create
from .ui import escaped


class NewFaction(Form, title="Создать фракцию"):
    name_field = discord.ui.TextInput(
        label="Название", max_length=60, placeholder="Название вашей фракции"
    )
    color = discord.ui.TextInput(label="Цвет роли", max_length=9, placeholder="#3366CC или 3368652")

    def __init__(self, panel):
        super().__init__()
        self.panel = panel

    async def on_submit(self, interaction):
        await self.panel.check(interaction)
        require_home(self.panel.bot, interaction)
        if not interaction.guild.me.guild_permissions.manage_roles:
            raise UserError("Julian требуется право управления ролями.")
        await interaction.response.defer()
        await create(self.panel.bot.db, interaction.user.id, str(self.name_field), str(self.color))
        await self.panel.redraw(interaction)


class FactionsPanel(CommunityView):
    async def render(self):
        uid = self.user_id
        rows = await self.bot.db.rows(
            "SELECT f.id,f.name,f.role_id,m.rank FROM faction_members m "
            "JOIN factions f ON f.id=m.faction_id WHERE m.user_id=? UNION ALL "
            "SELECT f.id,f.name,f.role_id,NULL FROM faction_invites i "
            "JOIN factions f ON f.id=i.faction_id "
            "WHERE i.user_id=? ORDER BY name",
            (uid, uid),
        )
        self.clear_items()
        self.page = min(self.page, max(0, (len(rows) - 1) // 10))
        shown = rows[self.page * 10 : self.page * 10 + 10]
        embed = discord.Embed(
            title="🏳️ Мои фракции",
            colour=0x5865F2,
            description="Управление и список участников доступны через /фракция.",
        )
        for row in shown:
            status = RANKS.get(row["rank"], "Приглашение")
            if row["rank"] and not row["role_id"]:
                status += " · роль ожидает создания"
            embed.add_field(
                name=f"#{row['id']} · {escaped(row['name'])}", value=status, inline=False
            )
        if not shown:
            embed.description = "Здесь появятся приглашения. Также можно создать свою фракцию."
        invites = [row for row in shown if row["rank"] is None]
        if invites:
            for label, action in (
                ("Принять приглашение", "accept"),
                ("Отклонить приглашение", "decline"),
            ):
                menu = discord.ui.Select(
                    placeholder=label,
                    options=[
                        discord.SelectOption(label=r["name"], value=str(r["id"])) for r in invites
                    ],
                )

                async def pick(interaction, select=menu, verb=action):
                    await self.check(interaction)
                    fid = int(select.values[0])
                    await interaction.response.defer()
                    await change(self.bot.db, fid, self.user_id, verb)
                    await self.redraw(interaction)

                menu.callback = pick
                self.add_item(menu)
        button = discord.ui.Button(label="Создать фракцию", emoji="🏳️", row=2)

        async def open_form(interaction):
            await self.check(interaction)
            await interaction.response.send_modal(NewFaction(self))

        button.callback = open_form
        self.add_item(button)
        if len(rows) > 10:
            for label, step in (("Назад", -1), ("Далее", 1)):
                button = discord.ui.Button(
                    label=label, row=3, disabled=not 0 <= self.page + step <= (len(rows) - 1) // 10
                )

                async def turn(interaction, delta=step):
                    await interaction.response.defer()
                    self.page += delta
                    await self.redraw(interaction)

                button.callback = turn
                self.add_item(button)
        return embed


def install_factions(bot):
    group = app_commands.Group(name="фракция", description="Членство и управление фракциями")

    @group.command(name="мои", description="Мои фракции, создание и приглашения")
    async def panel(interaction: discord.Interaction):
        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        await FactionsPanel(bot, interaction.user.id).open(interaction)

    async def apply(interaction, fid, verb, target=None, value=None):
        require_home(bot, interaction)
        if target and target.bot:
            raise UserError("Выберите участника сервера.")
        await interaction.response.defer(ephemeral=True)
        await change(bot.db, fid, interaction.user.id, verb, target.id if target else None, value)
        messages = {
            "invite": "Приглашение доступно участнику в /фракция мои.",
            "rank": "Полномочия обновлены.",
            "color": "Новый цвет сохранён.",
            "remove": "Участник исключён.",
            "leave": "Вы вышли из фракции.",
            "transfer": "Руководство передано.",
        }
        await interaction.followup.send(messages[verb], ephemeral=True)

    @group.command(name="пригласить", description="Пригласить участника во фракцию")
    async def invite(interaction: discord.Interaction, фракция: int, участник: discord.Member):
        await apply(interaction, фракция, "invite", участник)

    @group.command(name="права", description="Назначить полномочия участнику фракции")
    @app_commands.choices(
        уровень=[app_commands.Choice(name=v, value=k) for k, v in RANKS.items() if k != "owner"]
    )
    async def rank(
        interaction: discord.Interaction, фракция: int, участник: discord.Member, уровень: str
    ):
        await apply(interaction, фракция, "rank", участник, уровень)

    @group.command(name="цвет", description="Изменить цвет роли фракции")
    @app_commands.describe(цвет="Например, #3366CC или 3368652.")
    async def color(interaction: discord.Interaction, фракция: int, цвет: str):
        await apply(interaction, фракция, "color", value=цвет)

    @group.command(name="исключить", description="Исключить участника и снять роль фракции")
    async def remove(
        interaction: discord.Interaction, фракция: int, участник: discord.Member, подтвердить: bool
    ):
        if not подтвердить:
            raise UserError("Для исключения выберите подтверждение.")
        await apply(interaction, фракция, "remove", участник)

    @group.command(name="выйти", description="Покинуть фракцию. Пустая фракция будет распущена")
    async def leave(interaction: discord.Interaction, фракция: int, подтвердить: bool):
        if not подтвердить:
            raise UserError("Для выхода выберите подтверждение.")
        await apply(interaction, фракция, "leave")

    @group.command(name="передать", description="Передать место основателя участнику фракции")
    async def transfer(
        interaction: discord.Interaction, фракция: int, участник: discord.Member, подтвердить: bool
    ):
        if not подтвердить:
            raise UserError("Подтвердите передачу руководства.")
        await apply(interaction, фракция, "transfer", участник)

    @group.command(name="состав", description="Участники моей фракции и их полномочия")
    async def roster(
        interaction: discord.Interaction,
        фракция: int,
        страница: app_commands.Range[int, 1, 100000] = 1,
    ):
        require_home(bot, interaction)
        if not await bot.db.one(
            "SELECT 1 FROM faction_members WHERE faction_id=? AND user_id=?",
            (фракция, interaction.user.id),
        ):
            raise UserError("Состав доступен участникам фракции.")
        rows = await bot.db.rows(
            "SELECT user_id,rank FROM faction_members WHERE faction_id=? "
            "ORDER BY user_id LIMIT 20 OFFSET ?",
            (фракция, (страница - 1) * 20),
        )
        await interaction.response.send_message(
            "\n".join(f"<@{r['user_id']}> · {RANKS[r['rank']]}" for r in rows)
            or "Эта страница пуста.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def mine(interaction, current):
        if interaction.guild_id != bot.config.guild_id:
            return []
        rows = await bot.db.rows(
            "SELECT f.id,f.name FROM factions f JOIN faction_members m ON f.id=m.faction_id "
            "WHERE m.user_id=? ORDER BY f.name",
            (interaction.user.id,),
        )
        return [
            app_commands.Choice(name=r["name"], value=r["id"])
            for r in rows
            if str(current).casefold() in r["name"].casefold() or str(r["id"]) == str(current)
        ][:25]

    for command in (invite, rank, color, remove, leave, transfer, roster):
        command.autocomplete("фракция")(mine)
        descriptions = {
            "фракция": "Выберите свою фракцию по названию.",
            "участник": "Участник сервера.",
            "уровень": "Какие действия разрешить.",
            "страница": "Номер страницы списка.",
            "подтвердить": "Да — выполнить действие.",
        }
        app_commands.describe(
            **{p.name: descriptions.get(p.name, p.description) for p in command.parameters}
        )(command)
    bot.tree.add_command(group)
