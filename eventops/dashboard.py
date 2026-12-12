"""Private entry points for the organizer and member workspaces."""

import discord

from .access import can_setup, require_setup
from .attendance import reputation_name
from .community import postable_channel
from .community_ui import CommunityView, ProfileView, profile_embed
from .domain import UserError
from .profile_layout import SECTIONS, select_fields
from .profiles import checked_emoji
from .select_search import SearchableSelect
from .settings import format_settings, load_settings
from .ui import (
    EventsView,
    GroupsView,
    ResultsView,
    SafeView,
    add_back_button,
    consume_confirmation,
    error_reply,
    escaped,
    replace_view,
    require_organizer,
    selected_people,
)

ADM_COLOR = 0xA878FF
MEM_COLOR = 0x4DB6AC


def dashboard_metrics(embed, first, second, third, fourth):
    for name, value in (first, second):
        embed.add_field(name=name, value=f"**{value}**")
    embed.add_field(name="\u200b", value="\u200b")
    for name, value in (third, fourth):
        embed.add_field(name=name, value=f"**{value}**")


def action(view, label, emoji, row, callback, *, primary=False):
    button = discord.ui.Button(
        label=label,
        emoji=emoji,
        row=row,
        style=discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary,
    )
    button.callback = callback
    view.add_item(button)
    return button


def follow(view, label, emoji, row, make_view, *, primary=False):
    async def open_panel(interaction):
        if isinstance(view, CommunityView):
            await view.check(interaction)
        else:
            require_organizer(view.bot, interaction, user_id=view.user_id)
        target = make_view()
        await replace_view(interaction, target)

    return action(view, label, emoji, row, open_panel, primary=primary)


class OrganizerDashboard(SafeView):
    async def render(self):
        from .commands import AssignedView

        bot, uid = self.bot, self.user_id
        summary = await bot.db.one(
            """SELECT
               (SELECT count(*) FROM events
                WHERE archived=0 AND project=0 AND state NOT IN ('done','canceled')) AS events,
               (SELECT count(*) FROM tasks t JOIN events e ON e.id=t.event_id
                WHERE t.archived=0 AND e.archived=0 AND t.state!='done'
                AND e.state NOT IN ('done','canceled')) AS tasks,
               (SELECT count(*) FROM tasks t JOIN events e ON e.id=t.event_id
                WHERE t.archived=0 AND e.archived=0 AND t.state!='done' AND t.deadline<unixepoch()
                AND e.state NOT IN ('done','canceled')) AS overdue,
               (SELECT count(*) FROM reputation
                WHERE strikes>0 OR blocked_until>unixepoch()) AS strikes"""
        )
        embed = discord.Embed(title="Панель организатора", color=ADM_COLOR)
        dashboard_metrics(
            embed,
            ("🗓 Активные события и миты", summary["events"]),
            ("📋 Открытые задачи", summary["tasks"]),
            ("⏳ Просрочено", summary["overdue"]),
            ("⚖️ С неявками или ограничением", summary["strikes"]),
        )
        embed.set_footer(text="ADM · доступ организаторов")
        self.clear_items()
        for label, emoji, row, factory in (
            ("События", "🗓", 0, lambda: EventsView(bot, uid, "", return_to=self)),
            ("Миты", "🕒", 0, lambda: EventsView(bot, uid, "", kind="meet", return_to=self)),
            (
                "Проекты",
                "🗂",
                0,
                lambda: EventsView(bot, uid, "", return_to=self, kind="project"),
            ),
            ("Задачи", "📋", 0, lambda: AssignedView(bot, uid, return_to=self)),
            ("Группы", "📁", 0, lambda: GroupsView(bot, uid, return_to=self)),
            ("Ачивки", "🏆", 1, lambda: AchievementCatalog(self)),
            ("Вклады", "🏅", 1, lambda: ContributionCatalog(self)),
        ):
            follow(self, label, emoji, row, factory)
        from .moderation import can_manage
        from .moderation_ui import PlayerCatalog

        async def catalog(i):
            require_organizer(bot, i, user_id=uid)
            await replace_view(i, PlayerCatalog(bot, uid, moderation=await can_manage(bot, i)))

        guild = bot.get_guild(bot.config.guild_id)
        if guild and can_setup(bot, getattr(guild, "get_member", lambda _: None)(uid)):
            follow(self, "Настройки", "⚙️", 2, lambda: SettingsDashboard(self))
        action(self, "Список плохих детей", "⚖️", 1, catalog)
        return embed


class SettingsDashboard(SafeView):
    def __init__(self, parent):
        super().__init__(parent.bot, parent.user_id)
        self.parent = parent

    async def render(self):
        self.clear_items()
        values = await load_settings(self.bot)
        values.update(
            organizer_role_id=self.bot.config.organizer_role_id,
            event_role_id=self.bot.config.event_role_id,
            timezone=str(self.bot.config.timezone),
        )

        async def open_setup(interaction):
            from .setup_wizard import SetupWizard

            require_setup(self.bot, interaction)
            await replace_view(interaction, SetupWizard(self.bot, self.user_id))

        guild = self.bot.get_guild(self.bot.config.guild_id)
        embed = discord.Embed(
            title="⚙️ Настройки сервера", description=format_settings(values), color=ADM_COLOR
        )
        if guild and can_setup(self.bot, guild.get_member(self.user_id)):
            action(self, "Мастер настройки", "🧭", 0, open_setup, primary=True)
        else:
            embed.set_footer(text="Мастер открывает куратор бота")
        add_back_button(self, self.parent, label="К панели", row=2)
        return embed


class OrganizerCatalog(ResultsView):
    def __init__(self, parent):
        super().__init__(parent.bot, parent.user_id)
        self.parent = parent
        self.selected = None

    def choose(self, rows, *, placeholder):
        total = max(1, (len(rows) + 7) // 8)
        self.page = min(self.page, total - 1)
        shown = rows[self.page * 8 : self.page * 8 + 8]
        if shown:
            options = [
                discord.SelectOption(
                    label=f"#{r['id']} {r['name']}"[:100],
                    value=str(r["id"]),
                    default=r["id"] == self.selected,
                )
                for r in rows
            ]
            picker = SearchableSelect(
                placeholder=placeholder,
                row=0,
                options=options[self.page * 8 : (self.page + 1) * 8],
                search_options=options,
            )

            async def select(interaction):
                require_organizer(self.bot, interaction, user_id=self.user_id)
                self.selected = int(picker.values[0])
                self.focus = True
                await replace_view(interaction, self)

            picker.callback = select
            self.add_item(picker)
        self.page_controls(total)
        add_back_button(self, self.parent, label="К панели", row=1)
        return shown


class AchievementCatalog(OrganizerCatalog):
    async def render(self):
        rows = await self.bot.db.rows(
            "SELECT a.id,a.name,a.emoji,(SELECT count(*) FROM achievement_grants g "
            "WHERE g.achievement_id=a.id) AS grants FROM achievements a "
            "WHERE a.archived=0 ORDER BY a.name_key"
        )
        self.clear_items()
        shown = self.choose(rows, placeholder="Выбрать ачивку")
        embed = discord.Embed(
            title="🏆 Ачивки",
            color=ADM_COLOR,
            description="\n".join(
                f"{r['emoji']} **{escaped(r['name'])}** · выдано {r['grants']}" for r in shown
            )
            or "Каталог пока пуст.",
        )

        async def make(interaction):
            require_organizer(self.bot, interaction, user_id=self.user_id)
            await interaction.response.send_modal(AchievementForm(self))

        action(self, "Создать", "➕", 1, make, primary=True)
        selected = next((r for r in shown if r["id"] == self.selected), None)
        if selected:
            embed.set_footer(text=f"Выбрана: {selected['name']}")

            async def grant(interaction):
                require_organizer(self.bot, interaction, user_id=self.user_id)
                await interaction.response.send_modal(
                    AchievementGrant(self.bot, self.user_id, selected, self)
                )

            action(self, "Выдать", "🏅", 1, grant)
        return embed


class AchievementGrant(discord.ui.Modal, title="Выдать ачивку"):
    def __init__(self, bot, actor, award, catalog=None):
        super().__init__(timeout=600)
        self.bot, self.actor, self.award, self.catalog = bot, actor, award, catalog
        self.people = discord.ui.UserSelect(min_values=1, max_values=25)
        self.add_item(
            discord.ui.Label(text="Кому выдать", description=award["name"], component=self.people)
        )

    async def on_submit(self, interaction):
        require_organizer(self.bot, interaction, user_id=self.actor)
        recipients = selected_people(interaction, self.people.values)
        await interaction.response.defer(ephemeral=True, thinking=self.catalog is None)
        added = await self.bot.community.profiles.grant_many(
            self.award["name"], recipients, self.actor, achievement_id=self.award["id"]
        )
        text = f"Выдано: {added}. Уже имели ачивку: {len(recipients) - added}."
        if self.catalog:
            await interaction.edit_original_response(
                embed=await self.catalog.render(), view=self.catalog
            )
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.edit_original_response(content=text)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class AchievementForm(discord.ui.Modal, title="Новая ачивка"):
    def __init__(self, view):
        super().__init__(timeout=600)
        self.view = view
        self.name = discord.ui.TextInput(max_length=60, placeholder="Например, первый доклад")
        self.emoji = discord.ui.TextInput(max_length=256, placeholder="Например, 🏅")
        self.add_item(discord.ui.Label(text="Название", component=self.name))
        self.add_item(discord.ui.Label(text="Эмодзи", component=self.emoji))

    async def on_submit(self, interaction):
        view = self.view
        require_organizer(view.bot, interaction, user_id=view.user_id)
        await interaction.response.defer()
        icon = await checked_emoji(str(self.emoji), interaction.guild, view.bot)
        view.selected = await view.bot.community.profiles.achievement(
            str(self.name), icon, view.user_id
        )
        await interaction.edit_original_response(embed=await view.render(), view=view)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class ContributionCatalog(OrganizerCatalog):
    def __init__(self, parent):
        super().__init__(parent)
        self.grants_page = 0

    async def render(self):
        from .profiles import CONTRIBUTIONS

        rows = await self.bot.db.rows(
            "SELECT id,name,emoji,archived FROM contribution_types ORDER BY archived,name_key,id"
        )
        historical = {
            r["kind"]
            for r in await self.bot.db.rows(
                "SELECT kind FROM event_credits "
                "UNION SELECT legacy_kind FROM standalone_contributions"
            )
        }
        rows += [
            dict(id=-idx, name=f"{name} · прежний вид", legacy=key, archived=False)
            for idx, (key, name) in enumerate(CONTRIBUTIONS.items(), 1)
            if key != "player" and (key in historical or key in ("organizer", "other"))
        ]
        self.clear_items()
        if not any(row["id"] == self.selected for row in rows):
            self.selected = rows[0]["id"] if rows else None
        index = next((i for i, row in enumerate(rows) if row["id"] == self.selected), None)
        if index is not None and getattr(self, "focus", False):
            self.page = index // 8
            self.focus = False
        self.page = min(self.page, max(0, (len(rows) - 1) // 8))
        page = rows[self.page * 8 : (self.page + 1) * 8]
        selected = next((r for r in page if r["id"] == self.selected), page[0] if page else None)
        self.selected = selected["id"] if selected else None
        self.choose(rows, placeholder="Выбрать вид вклада")
        embed = discord.Embed(title="🏅 Вклад", color=ADM_COLOR)

        async def make(i):
            require_organizer(self.bot, i, user_id=self.user_id)
            await i.response.send_modal(ContributionEditForm(self))

        action(self, "Создать вид", "✨", 2, make)
        if not selected:
            embed.description = "Создай вид вклада, чтобы назначать его участникам."
            return embed
        cursor = getattr(self, "seen_type", None)
        if cursor != selected["id"]:
            self.grants_page = 0
            self.seen_type = selected["id"]
        legacy = selected.get("legacy")
        grants = (
            await self.bot.db.rows(
                "SELECT c.user_id,c.event_id,e.title FROM event_credits c JOIN events e "
                "ON e.id=c.event_id WHERE c.kind=? UNION ALL "
                "SELECT user_id,NULL,NULL FROM standalone_contributions WHERE legacy_kind=? "
                "ORDER BY 2 DESC,1",
                (legacy, legacy),
            )
            if legacy
            else await self.bot.db.rows(
                """SELECT g.user_id,g.event_id,e.title
               FROM contribution_grants g JOIN events e ON e.id=g.event_id WHERE g.type_id=?
               UNION ALL SELECT user_id,NULL,NULL FROM standalone_contributions WHERE type_id=?
               UNION ALL SELECT c.user_id,c.event_id,e.title FROM event_credits c
               JOIN contribution_types t ON t.legacy_key=c.kind
               JOIN events e ON e.id=c.event_id WHERE t.id=?
               ORDER BY 2 DESC,1""",
                (selected["id"],) * 3,
            )
        )
        embed.title = f"🏅 {selected['name']}"
        embed.description = (
            f"Получатели **{len({r['user_id'] for r in grants})}** · Назначения **{len(grants)}**"
            + (" · В архиве" if selected["archived"] else "")
        )
        self.grants_page = min(self.grants_page, max(0, (len(grants) - 1) // 10))
        embed.add_field(
            name="Получатель · событие",
            value="\n".join(
                f"<@{r['user_id']}> · "
                + (
                    f"#{r['event_id']} {escaped(r['title'])[:55]}"
                    if r["event_id"]
                    else "Без события"
                )
                for r in grants[self.grants_page * 10 : (self.grants_page + 1) * 10]
            )[:1024]
            or "Пока нет назначений.",
            inline=False,
        )
        for label, emoji, step in (("Раньше", "⬅️", -1), ("Дальше", "➡️", 1)):
            if 0 <= (self.grants_page + step) * 10 < len(grants):

                async def flip(i, delta=step):
                    self.grants_page += delta
                    await replace_view(i, self)

                action(self, label, emoji, 3, flip)

        async def grant(i, present):
            require_organizer(self.bot, i, user_id=self.user_id)
            await replace_view(i, ContributionRecipients(self, selected, present))

        async def edit(i):
            await i.response.send_modal(ContributionEditForm(self, selected))

        async def archive(i):
            await replace_view(i, ContributionArchive(self, selected))

        if not selected["archived"]:
            action(self, "Назначить", "➕", 2, lambda i: grant(i, True), primary=True)
            if not legacy:
                action(self, "Изменить вид", "✏️", 2, edit)
                action(self, "Архивировать", "🗄️", 2, archive)
        action(self, "Снять", "➖", 2, lambda i: grant(i, False))
        return embed


class ContributionRecipients(ResultsView):
    def __init__(self, parent, selected, present):
        super().__init__(parent.bot, parent.user_id)
        self.parent, self.selected, self.present = parent, selected, present
        self.event_id = None
        self.users = []
        self.reputation_rule = None

    async def render(self):
        from .domain import EVENT_SIDE, task_code

        self.clear_items()
        legacy = self.selected.get("legacy")
        if self.present:
            rows = await self.bot.planner.all_events()
            rows = [r for r in rows if (legacy or r["side"] == "MEM") and r["state"] == "done"]
        else:
            rows = await self.bot.db.rows(
                f"""SELECT e.id,e.title,{EVENT_SIDE} AS side,
                    (SELECT min(group_id) FROM event_groups WHERE event_id=e.id) AS group_no,
                    (SELECT g.name FROM event_groups m JOIN groups g ON g.id=m.group_id
                     WHERE m.event_id=e.id ORDER BY m.group_id LIMIT 1) AS group_name
                    FROM events e WHERE e.id IN (
                      SELECT event_id FROM contribution_grants WHERE type_id=?
                      UNION SELECT event_id FROM event_credits WHERE kind=?
                    ) ORDER BY e.id DESC""",
                (self.selected["id"], legacy),
            )
        options = [
            discord.SelectOption(label="Без события", value="none", default=self.event_id is None)
        ]
        for row in rows:
            code = task_code(row, row["side"] or "MEM") if row["group_no"] else f"#{row['id']}"
            options.append(
                discord.SelectOption(
                    label=f"{code} · {row['title']}"[:100],
                    value=str(row["id"]),
                    default=row["id"] == self.event_id,
                )
            )
        picker = SearchableSelect(
            placeholder="Найти завершённое событие или выбрать «Без события»",
            always_search=True,
            options=options,
            row=0,
        )

        async def select(i):
            self.event_id = None if picker.values[0] == "none" else int(picker.values[0])
            await replace_view(i, self)

        picker.callback = select
        if options:
            self.add_item(picker)

        from .ui import default_users

        members = discord.ui.UserSelect(
            placeholder="Выбери одного или нескольких участников",
            min_values=1,
            max_values=25,
            row=1,
            default_values=default_users(self.users),
        )

        async def pick(i):
            if any(user.bot for user in members.values):
                raise UserError("Выбери участников сервера.")
            self.users = [user.id for user in members.values]
            await replace_view(i, self)

        members.callback = pick
        self.add_item(members)

        if self.present:
            from .reputation_ui import load_rules, rule_picker

            entries = await load_rules(self.bot.db, "community")
            if entries:
                selected = rule_picker(entries, optional=True, selected=self.reputation_rule, row=3)

                async def award(i):
                    require_organizer(self.bot, i, user_id=self.user_id)
                    self.reputation_rule = next(iter(selected.values), None)
                    await replace_view(i, self)

                selected.placeholder = "Добавить баллы за вклад"
                selected.callback = award
                self.add_item(selected)

        async def confirm(i):
            require_organizer(self.bot, i, user_id=self.user_id)
            if not self.users:
                raise UserError("Выбери хотя бы одного участника.")
            if not await consume_confirmation(self, i):
                return
            profiles = self.bot.community.profiles
            if legacy:
                await profiles.event_credits_batch(
                    self.event_id,
                    self.users,
                    legacy,
                    self.user_id,
                    present=self.present,
                    reputation_rule=self.reputation_rule,
                )
            else:
                await profiles.set_contributions(
                    self.event_id,
                    self.users,
                    self.selected["id"],
                    self.user_id,
                    present=self.present,
                    reputation_rule=self.reputation_rule,
                )
            self.bot.roles.requested = True
            await i.edit_original_response(embed=await self.parent.render(), view=self.parent)

        verb = "Назначить" if self.present else "Снять"
        action(self, verb, "➕" if self.present else "➖", 2, confirm, primary=self.present)
        add_back_button(self, self.parent, label="К виду вклада", row=2)
        return discord.Embed(
            title=f"{verb} · {self.selected['name']}",
            description=(
                (f"Событие #{self.event_id}" if self.event_id else "Без события")
                + "\nПолучатели · "
                + (", ".join(f"<@{uid}>" for uid in self.users) or "выбери участников")
            ),
            color=ADM_COLOR,
        )


class ContributionEditForm(discord.ui.Modal):
    def __init__(self, view, chosen=None):
        super().__init__(title="Изменить вклад" if chosen else "Новый вклад", timeout=600)
        self.view, self.chosen = view, chosen
        self.name = discord.ui.TextInput(max_length=60, default=chosen["name"] if chosen else None)
        self.emoji = discord.ui.TextInput(
            max_length=256,
            required=False,
            default=chosen["emoji"] if chosen else None,
            placeholder="Например, 🎭 или :fire:",
        )
        self.add_item(discord.ui.Label(text="Название", component=self.name))
        self.add_item(discord.ui.Label(text="Эмодзи", component=self.emoji))

    async def on_submit(self, interaction):
        view = self.view
        require_organizer(view.bot, interaction, user_id=view.user_id)
        await interaction.response.defer()
        raw = str(self.emoji).strip()
        if self.chosen and raw == self.chosen["emoji"]:
            icon = raw
        else:
            icon = await checked_emoji(raw, interaction.guild, view.bot) if raw else ""
        view.selected = await view.bot.community.profiles.set_contribution_type(
            str(self.name),
            icon,
            view.user_id,
            type_id=self.chosen["id"] if self.chosen else None,
            expected=self.chosen,
        )
        view.focus = True
        await interaction.edit_original_response(embed=await view.render(), view=view)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class ContributionArchive(SafeView):
    def __init__(self, parent, chosen):
        super().__init__(parent.bot, parent.user_id)
        self.parent, self.chosen = parent, chosen

    async def render(self):
        self.clear_items()
        embed = discord.Embed(
            title="Архивировать вид вклада?",
            description=(
                f"**{escaped(self.chosen['name'])}** будет скрыт из доступных видов вклада. "
                "История уже начисленного вклада сохранится."
            ),
            color=ADM_COLOR,
        )

        async def confirm(interaction):
            require_organizer(self.bot, interaction, user_id=self.user_id)
            if not await consume_confirmation(self, interaction):
                return
            await self.bot.community.profiles.set_contribution_type(
                self.chosen["name"],
                self.chosen["emoji"],
                self.user_id,
                type_id=self.chosen["id"],
                archived=True,
                expected=self.chosen,
            )
            self.parent.selected = None
            await interaction.edit_original_response(
                embed=await self.parent.render(), view=self.parent
            )

        button = action(self, "Подтвердить архивирование", "🗄️", 0, confirm)
        button.style = discord.ButtonStyle.danger
        add_back_button(self, self.parent, label="Отмена", row=0, close=True)
        return embed


class MemberCabinet(CommunityView):
    async def render(self):
        from .faction_ui import FactionsPanel
        from .workspace import MyWorkspace

        uid = self.user_id
        snapshot = await self.bot.community.profiles.snapshot(uid)
        self.clear_items()
        reputation = snapshot["reputation"]
        embed = discord.Embed(title="Личный кабинет", color=MEM_COLOR)
        dashboard_metrics(
            embed,
            ("⚖️ Репутация", f"{reputation_name(reputation)} · {reputation['score']:+d}"),
            ("🗓 Посещено", snapshot["counts"]["player"]),
            ("🎭 Персонажи", len(snapshot["characters"])),
            ("🏆 Достижения", len(snapshot["achievements"])),
        )
        embed.set_footer(text="MEM · видно только тебе")

        def detail(tab):
            view = ProfileView(self.bot, uid, snapshot, return_to=self)
            view.tab = tab
            return view

        follow(self, "Профиль", "👤", 0, lambda: detail("events"))
        follow(self, "Персонажи", "🎭", 0, lambda: detail("characters"))
        follow(self, "Достижения", "🏆", 0, lambda: detail("achievements"))
        follow(
            self,
            "Мои задачи",
            "📋",
            1,
            lambda: MyWorkspace(self.bot, uid, admin=False, return_to=self),
        )
        follow(self, "Фракции", "🏳️", 1, lambda: FactionsPanel(self.bot, uid, return_to=self))
        follow(self, "Опубликовать профиль", "📣", 2, lambda: PublishProfile(self), primary=True)
        return embed


class MemberGuide(MemberCabinet):
    async def render(self):
        from .workspace import MyWorkspace

        embed = await super().render()
        embed.title = "🧭 Гайд · быстрые переходы"
        embed.description = "Выбери раздел, чтобы сразу открыть его панель."

        def events():
            view = MyWorkspace(self.bot, self.user_id, admin=False, return_to=self)
            view.section = "event"
            return view

        follow(self, "Мои события", "🗓️", 1, events)

        async def stars(interaction):
            await self.check(interaction)
            await interaction.response.defer()
            snapshot = await self.bot.community.profiles.snapshot(self.user_id)
            view = ProfileView(self.bot, self.user_id, snapshot, return_to=self)
            view.tab = "kudos"
            await interaction.edit_original_response(embed=await view.render(), view=view)

        action(self, "Звёзды", "⭐", 0, stars)
        return embed


class PublishProfile(CommunityView):
    def __init__(self, parent):
        super().__init__(parent.bot, parent.user_id)
        self.parent = parent
        self.selected = ("репутация", "статистика", "ачивки")

    async def render(self):
        self.clear_items()
        snapshot = select_fields(
            await self.bot.community.profiles.snapshot(self.user_id),
            [(section, []) for section in self.selected],
        )
        embed = profile_embed(snapshot)
        embed.title = "📣 Предпросмотр публикации"
        embed.set_footer(text="Выбери разделы и подтверди отправку в этот канал")
        picker = SearchableSelect(
            placeholder="Разделы профиля",
            min_values=1,
            max_values=len(SECTIONS),
            row=0,
            options=[
                discord.SelectOption(
                    label=section.capitalize(), value=section, default=section in self.selected
                )
                for section in SECTIONS
            ],
        )

        async def select(interaction):
            await self.check(interaction)
            self.selected = tuple(picker.values)
            await replace_view(interaction, self)

        async def confirm(interaction):
            from .players import ConfirmProfile

            await self.check(interaction)
            if not postable_channel(interaction.channel, interaction.user, sending=True):
                raise UserError("Открой личный кабинет в канале, где можешь писать.")
            await interaction.response.send_message(
                f"Опубликовать выбранные разделы в <#{interaction.channel_id}>?",
                embed=embed,
                view=ConfirmProfile(self.bot, snapshot, interaction.channel_id, "channel"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        picker.callback = select
        self.add_item(picker)
        action(self, "Продолжить", "📣", 1, confirm, primary=True)
        add_back_button(self, self.parent, label="В кабинет", row=1)
        return embed
