"""Participant-facing faction commands and invitation inbox."""

import discord
from discord import app_commands

from .access import require_home
from .community_ui import CommunityView, Form
from .domain import UserError
from .factions import RIGHTS, change, create, save_template
from .select_search import SearchableSelect
from .ui import add_back_button, escaped


class NewFaction(Form, title="Создать фракцию"):
    name_field = discord.ui.TextInput(
        label="Название", max_length=60, placeholder="Название вашей фракции"
    )
    color = discord.ui.TextInput(label="Цвет роли", max_length=9, placeholder="sRGB · #F22F23")

    def __init__(self, panel):
        super().__init__()
        self.panel = panel

    async def on_submit(self, interaction):
        await self.panel.check(interaction)
        require_home(self.panel.bot, interaction)
        await interaction.response.defer()
        await create(self.panel.bot.db, interaction.user.id, str(self.name_field), str(self.color))
        await self.panel.redraw(interaction)


class TemplateForm(Form, title="Шаблон полномочий"):
    def __init__(self, bot, actor, fid, template):
        super().__init__()
        self.bot, self.actor, self.fid = bot, actor, fid
        self.template_id = (template or {}).get("id")
        self.name_field = discord.ui.TextInput(
            max_length=40, default=(template or {}).get("name"), placeholder="Например, координатор"
        )
        self.permissions = SearchableSelect(
            max_values=len(RIGHTS),
            options=[
                discord.SelectOption(
                    label=label,
                    value=str(bit),
                    default=bool((template or {}).get("flags", 0) & bit),
                )
                for bit, label in RIGHTS.items()
            ],
        )
        self.add_item(discord.ui.Label(text="Название", component=self.name_field))
        self.add_item(
            discord.ui.Label(text="Что может участник с этим шаблоном?", component=self.permissions)
        )

    async def search_access(self, interaction):
        require_home(self.bot, interaction)
        if self.actor != interaction.user.id:
            raise UserError("Откройте собственную форму.")

    async def on_submit(self, interaction):
        require_home(self.bot, interaction)
        if self.actor != interaction.user.id:
            raise UserError("Откройте собственную форму.")
        await interaction.response.defer(ephemeral=True)
        await save_template(
            self.bot.db,
            self.fid,
            self.actor,
            str(self.name_field),
            sum(set(map(int, self.permissions.values))),
            template_id=self.template_id,
        )
        await interaction.followup.send(
            "Шаблон сохранён. Назначьте его через /фракция права.", ephemeral=True
        )


class FactionsPanel(CommunityView):
    def __init__(self, bot, user_id, *, return_to=None):
        super().__init__(bot, user_id)
        self.return_to = return_to

    async def render(self):
        uid = self.user_id
        rows = await self.bot.db.rows(
            "SELECT f.id,f.name,f.role_id,m.rank,t.name AS template FROM faction_members m "
            "LEFT JOIN faction_templates t ON t.id=m.template_id "
            "JOIN factions f ON f.id=m.faction_id WHERE m.user_id=? UNION ALL "
            "SELECT f.id,f.name,f.role_id,NULL,NULL FROM faction_invites i "
            "JOIN factions f ON f.id=i.faction_id "
            "WHERE i.user_id=? ORDER BY name",
            (uid, uid),
        )
        self.clear_items()
        self.page = min(self.page, max(0, (len(rows) - 1) // 10))
        shown = rows[self.page * 10 : self.page * 10 + 10]
        embed = discord.Embed(
            title="🏳️ Моя фракция",
            colour=0x5865F2,
            description="Управление и список участников доступны через /фракция.",
        )
        for row in shown:
            status = (
                ("Глава" if row["rank"] == "owner" else row["template"] or "Участник")
                if row["rank"]
                else "Приглашение"
            )
            if row["rank"] and not row["role_id"]:
                status += " · роль ожидает создания"
            embed.add_field(
                name=f"#{row['id']} · {escaped(row['name'])}", value=escaped(status), inline=False
            )
        if not shown:
            embed.description = "Здесь появятся приглашения. Также можно создать свою фракцию."
        invites = [row for row in shown if row["rank"] is None]
        if invites:
            for label, action in (
                ("Принять приглашение", "accept"),
                ("Отклонить приглашение", "decline"),
            ):
                menu = SearchableSelect(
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
        if not any(row["rank"] for row in rows):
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
        if self.return_to:
            add_back_button(self, self.return_to, label="Назад", row=4)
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
            "delete_template": "Шаблон удалён. Его полномочия сняты.",
            "color": "Новый цвет сохранён.",
            "remove": "Участник исключён.",
            "leave": "Вы вышли из фракции.",
            "transfer": "Руководство передано.",
        }
        await interaction.followup.send(messages[verb], ephemeral=True)

    @group.command(name="пригласить", description="Пригласить участника во фракцию")
    async def invite(interaction: discord.Interaction, фракция: int, участник: discord.Member):
        await apply(interaction, фракция, "invite", участник)

    @group.command(name="права", description="Назначить один шаблон участнику или снять его")
    async def rank(
        interaction: discord.Interaction, фракция: int, участник: discord.Member, шаблон: int
    ):
        await apply(interaction, фракция, "rank", участник, шаблон)

    @group.command(name="шаблон", description="Создать или изменить шаблон прав своей фракции")
    async def template(interaction: discord.Interaction, фракция: int, шаблон: int | None = None):
        require_home(bot, interaction)
        if not await bot.db.one(
            "SELECT 1 FROM faction_members WHERE faction_id=? AND user_id=? AND rank='owner'",
            (фракция, interaction.user.id),
        ):
            raise UserError("Редактор шаблонов доступен главе фракции.")
        saved = (
            await bot.db.one(
                "SELECT * FROM faction_templates WHERE faction_id=? AND id=?", (фракция, шаблон)
            )
            if шаблон is not None
            else None
        )
        if шаблон is not None and not saved:
            raise UserError("Шаблон недоступен.")
        await interaction.response.send_modal(
            TemplateForm(bot, interaction.user.id, фракция, saved)
        )

    @group.command(
        name="удалить_шаблон", description="Снять полномочия этого шаблона и удалить его"
    )
    async def delete_template(
        interaction: discord.Interaction, фракция: int, шаблон: int, подтвердить: bool
    ):
        if not подтвердить:
            raise UserError("Подтвердите удаление шаблона.")
        await apply(interaction, фракция, "delete_template", value=шаблон)

    @group.command(name="цвет", description="Изменить цвет роли фракции")
    @app_commands.describe(цвет="sRGB · например, #F22F23")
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
            "SELECT m.user_id,m.rank,t.name AS template FROM faction_members m "
            "LEFT JOIN faction_templates t ON t.id=m.template_id WHERE m.faction_id=? "
            "ORDER BY user_id LIMIT 20 OFFSET ?",
            (фракция, (страница - 1) * 20),
        )
        await interaction.response.send_message(
            "\n".join(
                f"<@{r['user_id']}> · "
                + ("Глава" if r["rank"] == "owner" else escaped(r["template"] or "Участник"))
                for r in rows
            )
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

    async def templates(interaction, current):
        if interaction.guild_id != bot.config.guild_id:
            return []
        rows = await bot.db.rows(
            "SELECT t.id,t.name FROM faction_templates t JOIN faction_members m "
            "ON m.faction_id=t.faction_id WHERE m.user_id=? AND m.faction_id=? ORDER BY t.name",
            (interaction.user.id, getattr(interaction.namespace, "фракция", None)),
        )
        if interaction.command and interaction.command.qualified_name == rank.qualified_name:
            rows.insert(0, {"id": 0, "name": "Без полномочий"})
        return [
            app_commands.Choice(name=r["name"], value=r["id"])
            for r in rows
            if str(current).casefold() in r["name"].casefold() or str(r["id"]) == str(current)
        ]

    for command in (rank, template, delete_template):
        command.autocomplete("шаблон")(templates)
    for command in (
        invite,
        rank,
        color,
        remove,
        leave,
        transfer,
        roster,
        template,
        delete_template,
    ):
        command.autocomplete("фракция")(mine)
        descriptions = {
            "фракция": "Выберите свою фракцию по названию.",
            "участник": "Участник сервера.",
            "шаблон": "Выберите шаблон. В редакторе оставьте пустым для создания.",
            "страница": "Номер страницы списка.",
            "подтвердить": "Да — выполнить действие.",
        }
        app_commands.describe(
            **{p.name: descriptions.get(p.name, p.description) for p in command.parameters}
        )(command)
    bot.tree.add_command(group)
