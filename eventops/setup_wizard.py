"""Первоначальная настройка из одного сообщения /с джул."""

import json

import discord

from .access import can_setup, require_setup
from .bot_feedback import WELCOME
from .domain import UserError, fetch_one, record_change
from .feedback_setup import CriteriaForm, FeedbackTemplate
from .navigation import NavigationSearch, matches_intent
from .notifications import (
    EVENT_REMINDERS,
    REMINDER_TYPES,
    delivery_select,
    destination,
    event_offsets,
    publication_destination,
    save_group_reminder,
)
from .reminder_intervals import EXAMPLE, format_offsets
from .select_search import SearchableModal, SearchableSelect
from .settings import save_settings
from .task_reminders import ReminderForm
from .timezones import EXAMPLES
from .ui import SafeView, error_reply, escaped, replace_view, selected_channel

SECTIONS = (
    (
        "Календарь и группы",
        "🧭",
        "Пространства ADM и MEM, импорт из Discord, виды вклада",
        "ивенты события категории проекты миты импорт вклад",
    ),
    (
        "Роли и доступ",
        "🔑",
        "Куратор, организаторы, роль участия и ограничения",
        "права безопасность кто может админ администратор участник санкции бан неявки",
    ),
    (
        "Каналы",
        "📣",
        "Анонсы, голосовой канал, отзывы, журнал и поддержка",
        "куда отправлять писать публиковать анонс пост войс голосовой форум лог фидбек канал "
        "каналы обсуждения отзывы журнал юлиан джулиан бот поддержка modmail переписка лс "
        "ошибки сбои доставка очередь приветствие вход новичок новые участники",
    ),
    (
        "Даты и часовой пояс",
        "🌍",
        "Часовой пояс Julian для дат и расписания",
        "время таймзона timezone msk мск москва смещение часы",
    ),
    (
        "Напоминания",
        "🔔",
        "Каналы и интервалы для событий и сроков задач",
        "уведомления напомнить дедлайны сроки интервал личка лс сообщения рассылка",
    ),
    (
        "Форма отзыва",
        "💬",
        "Критерии оценки, комментарии и анонимность",
        "отзывы о событии фидбек оценки вопросы анонимно анонимность форма критерии",
    ),
    (
        "Репутация",
        "⚖️",
        "Баллы, допуск, восстановление и уведомления",
        "баланс штраф награда вклад нарушение доступ допуск неявка",
    ),
)
GROUPS, ROLES, CHANNELS, TIMEZONE, REMINDERS, REVIEWS, REPUTATION = range(len(SECTIONS))
PAGE_SIZE = 25


def role_select(role_id=None, *, required=False):
    return discord.ui.RoleSelect(
        placeholder="Найдите роль по названию",
        min_values=int(required),
        required=required,
        default_values=[
            discord.SelectDefaultValue(id=role_id, type=discord.SelectDefaultValueType.role)
        ]
        if role_id
        else (),
    )


def channel_select(types, channel_id=None, *, required=False):
    return discord.ui.ChannelSelect(
        placeholder="Найдите канал по названию",
        channel_types=types,
        min_values=int(required),
        required=required,
        default_values=[
            discord.SelectDefaultValue(id=channel_id, type=discord.SelectDefaultValueType.channel)
        ]
        if channel_id
        else (),
    )


def format_task_schedule(config):
    if not config:
        return "Выключены"
    settings = json.loads(config)
    intervals = "за " + format_offsets(settings["offsets"])
    channel = settings["channel_id"]
    delivery = []
    if channel:
        delivery.append(f"<#{channel}>")
    if settings.get("users") or settings.get("user_id"):
        delivery.append("ЛС")
    where = " и ".join(delivery)
    return f"{where} · {intervals}"


class SetupWizard(SafeView):
    def __init__(self, bot, owner):
        super().__init__(bot, owner)
        self.step = GROUPS
        self.search_query = None
        self.group_id = None
        self.page = 0
        self.values = {}

    def check(self, interaction):
        require_setup(self.bot, interaction)
        if interaction.user.id != self.user_id:
            raise UserError("Открой свой мастер через /с джул.")

    async def interaction_check(self, interaction):
        try:
            self.check(interaction)
        except UserError as exc:
            await error_reply(interaction, exc)
            return False
        return True

    async def redraw(self, interaction):
        if not can_setup(self.bot, interaction.user, interaction.guild):
            self.stop()
            await interaction.edit_original_response(
                content="Настройки сохранены. Мастер закрыт.", embed=None, view=None
            )
            return
        await interaction.edit_original_response(embed=await self.render(), view=self)

    async def render(self):
        self.clear_items()
        self.values = await self.bot.db.one(
            "SELECT i.welcome_text,i.voice_channel_id,"
            "i.support_forum_id,i.support_roles,i.revision,"
            "i.native_group_id,i.setup_role_id,i.curator_user_id,"
            "i.moderation_roles,i.moderation_channel,i.publication_role_id, "
            "i.journal_channel,i.failure_channel,i.denied_channel_id, "
            "coalesce(i.restriction_role_id,"
            "(SELECT restriction_role FROM settings WHERE id=1)) AS restriction "
            "FROM instance i WHERE id=1"
        )
        self.values.update(
            organizer_role_id=self.bot.config.organizer_role_id,
            event_role_id=self.bot.config.event_role_id,
            timezone=str(self.bot.config.timezone),
        )
        indices = list(range(len(SECTIONS)))
        if self.search_query is not None:
            indices = self.find_sections(self.search_query)
            embed = discord.Embed(
                title="🔎 Настройки · поиск",
                description=(
                    "\n".join(
                        f"{SECTIONS[i][1]} **{SECTIONS[i][0]}** · {SECTIONS[i][2]}" for i in indices
                    )
                    if indices
                    else "Разделы не найдены. Попробуй «канал», «роли» или «дедлайн»."
                ),
                color=0xA878FF,
            )
            if indices:
                self.section_menu(indices)
            self.action("Все разделы", self.open_section(self.step), row=4)
            self.action("Поиск", self.open_search, row=4, emoji="🔎")
            return embed
        title, icon, _, _ = SECTIONS[self.step]
        embed = discord.Embed(title=f"{icon} Настройка · {title}", color=0xA878FF)
        self.section_menu(indices)
        if self.step in (GROUPS, REMINDERS):
            await self.groups(embed)
        elif self.step == ROLES:
            embed.description = (
                "**Куратор Julian** управляет настройками и аварийными правами.\n"
                "**Администратор сервера (ADM)** открывает все рабочие команды Julian. "
                "Нужна выбранная роль, даже владельцу; право Administrator её не заменяет. "
                "В интеграциях Discord разреши /с этой роли.\n"
                "**Участие** Julian выдаёт по «Интересно» на открытом событии. "
                "Роль снимается, когда открытых записей больше нет.\n"
                "**Ограничение** Julian выдаёт на время активной санкции за неявки, "
                "а после её истечения снимает. Пока действует санкция, роль участия не выдаётся.\n"
                "**Публикации** разрешают организатору с выбранной ролью отправлять посты "
                "через Julian в видимые каналы объявлений без права писать напрямую."
            )
            fields = (
                ("Администратор сервера (ADM)", "organizer_role_id"),
                ("Участие", "event_role_id"),
                ("Ограничение", "restriction"),
                ("Публикации в каналах объявлений", "publication_role_id"),
            )
            configured = [
                f"{label} · " + (f"<@&{self.values[key]}>" if self.values[key] else "не выбрана")
                for label, key in fields
            ]
            curator_role = self.values["setup_role_id"]
            curator_user = self.values["curator_user_id"]
            assignments = [
                f"<@&{curator_role}>" if curator_role else "",
                f"<@{curator_user}>" if curator_user else "",
            ]
            configured.insert(
                0,
                "Куратор Julian · " + (" · ".join(filter(None, assignments)) or "владелец сервера"),
            )
            embed.add_field(name="Выбрано сейчас", value="\n".join(configured), inline=False)
            self.modal("Доступ к модерации", ModerationSettings, emoji="⚖️")
            self.modal("Выбрать роли", RolesForm, emoji="🔑")
            self.modal("Права публикации", PublicationRoleForm, emoji="📣")
            guild = self.bot.get_guild(self.bot.config.guild_id)
            self.modal("Сроки хранения", PolicyForm.build, emoji="⏳")
            if guild and guild.owner_id == self.user_id:
                self.modal("Служебные роли", OwnerRoles, emoji="🛡️")
        elif self.step == CHANNELS:
            await self.channels(embed)
        elif self.step == TIMEZONE:
            embed.description = (
                f"**Сейчас** · {self.values['timezone']}\n"
                f"Так Julian читает даты и время. Примеры: {EXAMPLES}."
            )
            self.modal("Изменить пояс", TimezoneForm, emoji="🌍")
        elif self.step == REPUTATION:
            from .reputation_ui import PolicyPanel

            embed.description = "Общий баланс сервера влияет на доступ к событиям MEM."

            async def reputation(i):
                self.check(i)
                await replace_view(i, PolicyPanel(self))

            self.action("Настройки репутации", reputation, row=2, emoji="⚖️")
        else:
            embed.description = (
                "После сверки явки Julian предложит участникам эту форму. "
                "Здесь можно изменить критерии оценки. Анонимность, обязательность комментария "
                "и место обсуждения задаются в шаблоне отзывов."
            )
            self.modal("Пункты для оценки", CriteriaForm.build, emoji="⭐")
            self.modal("Шаблон отзывов", FeedbackTemplate.build, emoji="💬")
            self.action("Каналы отзывов", self.open_section(CHANNELS), row=3)
        self.navigation()
        return embed

    @staticmethod
    def find_sections(query):
        return [
            i
            for i, (name, _, description, keywords) in enumerate(SECTIONS)
            if matches_intent(query, name, description, keywords)
        ]

    def section_menu(self, indices):
        menu = SearchableSelect(
            placeholder="Что настроить?",
            row=0,
            options=[
                discord.SelectOption(
                    label=SECTIONS[i][0],
                    emoji=SECTIONS[i][1],
                    value=str(i),
                    description=SECTIONS[i][2],
                    default=self.search_query is None and i == self.step,
                )
                for i in indices
            ],
        )

        async def change(interaction):
            await self.open_section(int(menu.values[0]))(interaction)

        menu.callback = change
        self.add_item(menu)

    def open_section(self, section):
        async def go(interaction):
            self.check(interaction)
            await interaction.response.defer()
            self.step, self.search_query = section, None
            await self.redraw(interaction)

        return go

    async def open_search(self, interaction):
        async def find(submit, query):
            self.check(submit)
            await submit.response.defer()
            indices = self.find_sections(query)
            if len(indices) == 1:
                self.step, self.search_query = indices[0], None
            else:
                self.search_query = query
            await self.redraw(submit)

        await interaction.response.send_modal(
            NavigationSearch("Поиск настроек", "Например, форум, анонс, дедлайн", find)
        )

    async def channels(self, embed):
        def channel(cid, empty="Не выбран"):
            return f"<#{cid}>" if cid else empty

        post = await self.bot.db.one(
            "SELECT channel_id,role_id FROM announcement_defaults WHERE id=1"
        )
        template = await self.bot.db.one("SELECT channel,history FROM feedback_template WHERE id=1")
        if template is None:
            template = await self.bot.db.one(
                "SELECT feedback_channel AS channel,feedback_log AS history "
                "FROM settings WHERE id=1"
            )
        post, template = post or {}, template or {}
        embed.add_field(
            name="📣 События",
            value=f"Пост анонса · {channel(post.get('channel_id'))}\n"
            f"Голосовой канал · {channel(self.values['voice_channel_id'])}",
            inline=False,
        )
        embed.add_field(
            name="💬 Отзывы",
            value=f"Обсуждения событий · {channel(template.get('channel'))}\n"
            f"Журнал отзывов · {channel(template.get('history'), 'ЛС организатору')}",
            inline=False,
        )
        embed.add_field(
            name="Служебные каналы",
            value=f"Действия · {channel(self.values['journal_channel'])}\n"
            f"Сбои доставки · {channel(self.values['failure_channel'])}\n"
            f"Модерация · {channel(self.values['moderation_channel'])}\n"
            f"Поддержка · {channel(self.values['support_forum_id'])}",
            inline=False,
        )

        async def open_journal(i):
            await i.response.send_modal(JournalChannel(self))

        async def open_failures(i):
            await i.response.send_modal(JournalChannel(self, failures=True))

        self.action("Журнал действий", open_journal, row=3, emoji="📖")
        self.action("Сбои доставки", open_failures, row=3, emoji="⚠️")
        self.modal("Канал модерации", ModerationSettings, emoji="⚖️")
        self.modal("Анонсы", lambda wizard: AnnouncementForm(wizard, post), emoji="📣")
        self.modal("Голосовой", VoiceForm, emoji="🔊")
        self.modal("Шаблон отзывов", FeedbackTemplate.build, emoji="💬")
        self.modal("Поддержка", SupportForm, emoji="✉️")

        async def open_fallback(i):
            await i.response.send_modal(FallbackChannel(self))

        self.action("Подсказки при закрытых ЛС", open_fallback, row=3)
        self.action("Каналы напоминаний", self.open_section(REMINDERS), row=3, emoji="🔔")

        async def welcome(i):
            await i.response.send_modal(WelcomeForm(self))

        self.action("Приветствие", welcome, row=3, emoji="👋")

    async def groups(self, embed):
        rows = await self.bot.db.rows(
            "SELECT id,name,side,task_reminders FROM groups WHERE archived=0 ORDER BY name_key"
        )
        current = next((group for group in rows if group["id"] == self.group_id), None)
        if not current and rows:
            current = rows[0]
            self.group_id = current["id"]
        if not current:
            self.group_id = None
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        self.page = min(self.page, pages - 1)
        if rows:
            choices = [
                discord.SelectOption(
                    label=f"{r['side']} · {r['name']}",
                    value=str(r["id"]),
                    default=r["id"] == self.group_id,
                )
                for r in rows
            ]
            first = self.page * PAGE_SIZE
            pick = SearchableSelect(
                placeholder="Выбрать группу",
                row=1,
                options=choices[first : first + PAGE_SIZE],
                search_options=choices,
            )

            async def select(interaction):
                self.check(interaction)
                await interaction.response.defer()
                self.group_id = int(pick.values[0])
                await self.redraw(interaction)

            pick.callback = select
            self.add_item(pick)
        if self.step == GROUPS:
            embed.description = (
                "**ADM** — внутренние планы и задачи команды.\n"
                "**MEM** — события для участников, которые можно анонсировать в Discord.\n"
                "В одном событии можно объединить несколько групп одной стороны."
            )
            self.modal("Создать группу", GroupForm, emoji="📁")
            self.modal("Вид вклада", ContributionForm, emoji="🏅")
            embed.description += (
                "\nИмпорт добавляет в эту группу календаря Julian события, "
                "созданные прямо в Discord. Выбор действует при следующей синхронизации новых "
                "событий."
            )
            native = next((r for r in rows if r["id"] == self.values["native_group_id"]), None)
            if native:
                embed.add_field(
                    name="Группа импорта Discord", value=escaped(native["name"]), inline=False
                )
            if current and current["side"] == "MEM":
                self.action(
                    "Сохранять события Discord сюда",
                    self.set_import,
                    row=2,
                    disabled=current["id"] == self.values["native_group_id"],
                )
        else:
            embed.description = (
                "Выберите группу и тип события. Укажите общий канал и интервалы. "
                "Можно также включить личные напоминания участникам с выбранной ролью. "
                "Интервалы можно изменить в карточке конкретного события."
            )

            async def server_rules(i):
                await replace_view(i, ServerReminders(self))

            self.action("Общие правила сервера", server_rules, row=3, emoji="🔔")
            if current:
                schedules = await self.bot.db.rows(
                    "SELECT * FROM group_event_reminders WHERE group_id=? ORDER BY kind",
                    (self.group_id,),
                )
                for rule in schedules:
                    offsets = format_offsets(json.loads(rule["offsets"]))
                    embed.add_field(
                        name=REMINDER_TYPES[rule["kind"]],
                        value=f"<#{rule['channel_id']}> · {offsets} · "
                        + ("канал и ЛС" if rule["send_dm"] else "только канал"),
                        inline=False,
                    )
                if not schedules:
                    embed.add_field(name="События", value="Используются общие правила сервера.")
                embed.add_field(
                    name="Сроки задач",
                    value=format_task_schedule(current["task_reminders"]),
                )
                for kind in EVENT_REMINDERS:
                    if kind == "discord" and current["side"] != "MEM":
                        continue
                    saved = next((r for r in schedules if r["kind"] == kind), {})
                    self.modal(
                        REMINDER_TYPES[kind],
                        lambda w, k=kind, rule=saved: GroupEventForm(w, current, k, rule),
                    )
                if schedules:
                    self.modal(
                        "Сбросить правило",
                        lambda wizard: ResetGroupRule(wizard, current, schedules),
                    )
                self.modal(
                    "Сроки задач",
                    lambda wizard: ReminderForm(
                        wizard.bot,
                        wizard.user_id,
                        group_id=current["id"],
                        wizard=wizard,
                        saved=json.loads(current["task_reminders"] or "{}"),
                    ),
                )
            else:
                embed.add_field(
                    name="Групп пока нет", value="Создай первую в разделе «Календарь и группы»."
                )
        if pages > 1:
            for label, delta in (("‹ Группы", -1), ("Группы ›", 1)):

                async def turn(interaction, delta=delta):
                    await interaction.response.defer()
                    self.page += delta
                    await self.redraw(interaction)

                self.action(label, turn, row=3, disabled=not 0 <= self.page + delta < pages)

    async def set_import(self, interaction):
        self.check(interaction)
        group_id = self.group_id
        await interaction.response.defer()
        async with self.bot.db.transaction() as conn:
            self.check(interaction)
            group = await fetch_one(
                conn, "SELECT id FROM groups WHERE id=? AND side='MEM' AND archived=0", (group_id,)
            )
            if not group:
                raise UserError("Выбери действующую группу MEM.")
            result = await conn.execute(
                "UPDATE instance SET native_group_id=? WHERE id=1 AND native_group_id IS NOT ?",
                (group_id, group_id),
            )
            if result.rowcount:
                await record_change(
                    conn, self.user_id, "settings", "group.import", "group", group_id, {}
                )
        self.bot.roles.requested = True
        await self.redraw(interaction)

    def action(
        self,
        label,
        callback,
        *,
        row,
        disabled=False,
        emoji=None,
        style=discord.ButtonStyle.secondary,
    ):
        button = discord.ui.Button(
            label=label, row=row, disabled=disabled, emoji=emoji, style=style
        )

        async def run(interaction):
            self.check(interaction)
            await callback(interaction)

        button.callback = run
        self.add_item(button)

    def modal(self, label, form, *, emoji=None):
        async def show(interaction):
            await interaction.response.send_modal(await discord.utils.maybe_coroutine(form, self))

        self.action(label, show, row=2, emoji=emoji)

    def navigation(self):
        for label, delta in (("Назад", -1), ("Далее", 1)):
            target = self.step + delta
            self.action(
                label, self.open_section(target), row=4, disabled=not 0 <= target < len(SECTIONS)
            )
        self.action("Поиск", self.open_search, row=4, emoji="🔎")

        async def close(interaction):
            self.stop()
            await interaction.response.edit_message(
                content="Настройки закрыты.", embed=None, view=None
            )

        self.action("Закрыть", close, row=4)


class ServerReminders(SafeView):
    def __init__(self, wizard):
        super().__init__(wizard.bot, wizard.user_id)
        self.wizard = wizard

    async def interaction_check(self, i):
        return await self.wizard.interaction_check(i)

    async def render(self):
        from .ui import ReminderSettingsModal

        self.clear_items()
        e = discord.Embed(
            title="Общие правила напоминаний",
            description="Группа наследует эти интервалы, пока в ней нет собственного правила.",
        )
        for k in EVENT_REMINDERS:
            saved = await self.bot.notifier.settings(k)
            e.add_field(
                name=REMINDER_TYPES[k], value=format_offsets(saved["offsets"]) or "Выключены"
            )
            b = discord.ui.Button(label=REMINDER_TYPES[k], row=0)

            async def open_rule(i, k=k):
                self.wizard.check(i)
                rule = await self.bot.notifier.settings(k)
                await i.response.send_modal(
                    ReminderSettingsModal(self.bot, self.user_id, k, rule, wizard=self.wizard)
                )

            b.callback = open_rule
            self.add_item(b)
        back = discord.ui.Button(label="К группам", row=1)

        async def go(i):
            self.wizard.check(i)
            await replace_view(i, self.wizard)

        back.callback = go
        self.add_item(back)
        return e


class WizardForm(SearchableModal):
    def __init__(self, wizard):
        super().__init__(timeout=600)
        self.wizard = wizard
        self.revision = wizard.values.get("revision")

    async def search_access(self, interaction):
        self.wizard.check(interaction)

    def field(self, label, component, description=None):
        self.add_item(discord.ui.Label(text=label, component=component, description=description))
        return component

    async def defer_checked(self, interaction, **kwargs):
        await interaction.response.defer(**kwargs)
        self.wizard.check(interaction)

    async def update(self, interaction, updates):
        wizard = self.wizard
        wizard.check(interaction)
        if not updates:
            raise UserError("Выбери хотя бы одно изменение.")
        await self.defer_checked(interaction)
        await save_settings(wizard.bot, interaction.guild, wizard.user_id, self.revision, updates)
        await wizard.redraw(interaction)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class ContributionForm(WizardForm, title="Новый вид вклада"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.name = self.field(
            "Какой вклад отмечать в профилях?",
            discord.ui.TextInput(placeholder="Например, докладчик или наставник", max_length=60),
        )
        self.emoji = self.field(
            "Значок",
            discord.ui.TextInput(
                placeholder="Например, 🎤 или :microphone:", required=False, max_length=256
            ),
        )

    async def on_submit(self, interaction):
        from .profiles import checked_emoji

        wizard = self.wizard
        wizard.check(interaction)
        await self.defer_checked(interaction, ephemeral=True)
        icon = (
            await checked_emoji(str(self.emoji), interaction.guild, wizard.bot)
            if str(self.emoji).strip()
            else ""
        )
        await wizard.bot.community.profiles.set_contribution_type(
            str(self.name), icon, wizard.user_id
        )
        await interaction.followup.send(
            "Вид вклада добавлен. Выбери его в /с событие вклад.", ephemeral=True
        )


class GroupForm(WizardForm, title="Новая группа"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.name_input = self.field(
            "Название", discord.ui.TextInput(max_length=60, placeholder="Например, встречи команды")
        )
        self.side = self.field(
            "Пространство",
            SearchableSelect(
                options=[
                    discord.SelectOption(label="ADM · Работа команды", value="ADM"),
                    discord.SelectOption(label="MEM · События участников", value="MEM"),
                ]
            ),
        )

    async def on_submit(self, interaction):
        wizard = self.wizard
        wizard.check(interaction)
        await self.defer_checked(interaction)
        group = await wizard.bot.planner.add_group(
            str(self.name_input), self.side.values[0], actor=wizard.user_id
        )
        wizard.group_id = group["id"]
        await wizard.redraw(interaction)


class RolesForm(WizardForm, title="Роли Julian"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.inputs = {
            key: self.field(label, role_select(wizard.values.get(source)))
            for key, source, label in (
                (
                    "organizer_role_id",
                    "organizer_role_id",
                    "Администратор сервера (ADM)",
                ),
                ("event_role_id", "event_role_id", "Участие по «Интересно»"),
                ("restriction_role_id", "restriction", "Временное ограничение за неявки"),
            )
        }

    async def on_submit(self, interaction):
        updates = {key: field.values[0].id for key, field in self.inputs.items() if field.values}
        await self.update(interaction, updates)


class PublicationRoleForm(WizardForm, title="Права публикации"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.role = self.field(
            "Роль для публикации",
            role_select(wizard.values.get("publication_role_id")),
            "Пустой выбор отключает публикацию без права писать напрямую.",
        )

    async def on_submit(self, interaction):
        role_id = self.role.values[0].id if self.role.values else None
        await self.update(interaction, {"publication_role_id": role_id})


class PolicyForm(WizardForm, title="Сроки хранения в днях"):
    fields = {
        "undo_days": ("Срок отката", 90),
        "feedback_days": ("Приём отзывов", 90),
    }

    @classmethod
    async def build(cls, wizard):
        return cls(wizard, await wizard.bot.db.one("SELECT * FROM instance WHERE id=1"))

    def __init__(self, wizard, values):
        super().__init__(wizard)
        self.inputs = {
            k: self.field(label, discord.ui.TextInput(default=str(values[k]), max_length=2))
            for k, (label, _) in self.fields.items()
        }

    async def on_submit(self, i):

        w = self.wizard
        w.check(i)
        try:
            values = {k: int(str(field)) for k, field in self.inputs.items()}
        except ValueError as exc:
            raise UserError("Введи целое число дней.") from exc
        for k, value in values.items():
            label, limit = self.fields[k]
            if not 1 <= value <= limit:
                raise UserError(f"{label} · от 1 до {limit} дней.")
        await self.defer_checked(i)
        async with w.bot.db.transaction() as conn:
            cur = await conn.execute(
                "UPDATE instance SET undo_days=?,feedback_days=?,revision=revision+1 "
                "WHERE id=1 AND revision=?",
                (*values.values(), self.revision),
            )
            if not cur.rowcount:
                raise UserError("Настройки изменились. Открой мастер заново.")
            await record_change(
                conn, w.user_id, "settings", "retention.edit", "guild", i.guild_id, values
            )
        await w.redraw(i)


class OwnerRoles(WizardForm, title="Служебные роли"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.mode = self.field(
            "Действие",
            discord.ui.Select(
                options=[
                    discord.SelectOption(label=label, value=v)
                    for v, label in (
                        ("разрешить", "Разрешить выдачу роли"),
                        ("запретить", "Запретить выдачу роли"),
                    )
                ]
            ),
        )
        self.role = self.field("Роль", role_select(required=True))

    async def on_submit(self, i):
        from .access import require_owner
        from .role_admin import ConfirmRole

        w = self.wizard
        w.check(i)
        require_owner(w.bot, i)
        role = self.role.values[0].id if self.role.values else None
        mode = self.mode.values[0]
        if not role:
            raise UserError("Выбери роль.")
        panel = ConfirmRole(w.bot, w.user_id, role, mode, None)
        text = f"{mode.capitalize()} выдачу роли"
        await i.response.send_message(
            text + (f" · <@&{role}>?" if role else "?"),
            view=panel,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ModerationSettings(WizardForm, title="Доступ и канал модерации"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.roles = self.field(
            "Роли модерации",
            discord.ui.RoleSelect(
                min_values=0,
                max_values=10,
                required=False,
                default_values=[
                    discord.SelectDefaultValue(id=r, type=discord.SelectDefaultValueType.role)
                    for r in json.loads(wizard.values["moderation_roles"])
                ],
            ),
            "Пусто — действующая роль организатора.",
        )
        self.channel = self.field(
            "Закрытый канал модерации",
            channel_select([discord.ChannelType.text], wizard.values["moderation_channel"]),
        )

    async def on_submit(self, i):
        from .access import staff_channel

        w = self.wizard
        w.check(i)
        ids = [r.id for r in self.roles.values]
        if i.guild_id in ids or any(not i.guild.get_role(r) for r in ids):
            raise UserError("Выбери роли сервера, кроме @everyone.")
        ch = i.guild.get_channel(self.channel.values[0].id) if self.channel.values else None
        if self.channel.values and (
            not staff_channel(i.guild, ch) or not ch.permissions_for(i.guild.me).send_messages
        ):
            raise UserError("Выбери канал, закрытый для @everyone.")
        await self.defer_checked(i)
        async with w.bot.db.transaction() as conn:
            reserved = await conn.execute_fetchall(
                "SELECT role_id FROM managed_roles UNION SELECT role_id FROM factions "
                "UNION SELECT restriction_role FROM settings "
                "UNION SELECT restriction_role_id FROM instance"
            )
            if set(ids).intersection({w.bot.config.event_role_id, *[r[0] for r in reserved]}):
                raise UserError("Julian не должен сам выдавать роль модерации.")
            cur = await conn.execute(
                "UPDATE instance SET moderation_roles=?,moderation_channel=?,revision=revision+1 "
                "WHERE id=1 AND revision=?",
                (json.dumps(ids), ch.id if ch else None, self.revision),
            )
            if not cur.rowcount:
                raise UserError("Настройки изменились. Открой мастер заново.")
            await record_change(
                conn, w.user_id, "settings", "moderation.settings", "instance", 1, {}
            )
        from .role_guard import refresh_protection

        await refresh_protection(w.bot)
        await w.redraw(i)


class JournalChannel(WizardForm, title="Журнал действий"):
    def __init__(self, wizard, *, failures=False):
        super().__init__(wizard)
        self.failures = failures
        if failures:
            self.title = "Сбои доставки"
        self.channel = self.field(
            "Закрытый текстовый канал",
            channel_select(
                [discord.ChannelType.text],
                wizard.values["failure_channel" if failures else "journal_channel"],
            ),
            "Только для кураторов. Здесь будут адресаты и тексты неотправленных сообщений."
            if failures
            else "Очисти поле, чтобы отключить доставку.",
        )

    async def on_submit(self, i):
        from .access import staff_channel

        w = self.wizard
        w.check(i)
        ch = i.guild.get_channel(self.channel.values[0].id) if self.channel.values else None
        if self.channel.values and (
            not staff_channel(i.guild, ch) or not ch.permissions_for(i.guild.me).send_messages
        ):
            raise UserError("Выбери закрытый канал, в который Julian может писать.")
        await self.defer_checked(i)
        async with w.bot.db.transaction() as conn:
            column = "failure_channel" if self.failures else "journal_channel"
            cur = await conn.execute(
                f"UPDATE instance SET {column}=?,revision=revision+1 WHERE id=1 AND revision=?",
                (ch.id if ch else None, self.revision),
            )
            if not cur.rowcount:
                raise UserError("Настройки изменились. Открой мастер заново.")
            if self.failures:
                await conn.execute(
                    "DELETE FROM failure_alerts WHERE channel_id IS NOT ?", (ch.id if ch else None,)
                )
            await record_change(
                conn,
                w.user_id,
                "settings",
                "failures.channel" if self.failures else "journal.channel",
                "guild",
                i.guild_id,
                {},
            )
        await w.redraw(i)


class FallbackChannel(WizardForm, title="Подсказки при закрытых ЛС"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.channel = self.field(
            "Канал подсказок",
            channel_select([discord.ChannelType.text], wizard.values["denied_channel_id"]),
        )

    async def on_submit(self, i):
        channel = selected_channel(self.channel)
        if channel:
            destination(i.guild, channel, actor=i.user)
        await self.update(i, {"denied_channel_id": channel})


class WelcomeForm(WizardForm, title="Приветствие при входе"):
    def __init__(self, wizard, draft=None):
        super().__init__(wizard)
        self.text = self.field(
            "Текст личного сообщения",
            discord.ui.TextInput(
                style=discord.TextStyle.paragraph,
                required=False,
                max_length=2000,
                default=draft or wizard.values["welcome_text"] or WELCOME,
            ),
            "Очисти поле для сброса. Перед сохранением увидишь предпросмотр.",
        )

    async def on_submit(self, i):
        self.wizard.check(i)
        text = str(self.text).strip() or WELCOME
        if len(text.encode("utf-16-le")) // 2 > 2000:
            raise UserError("Сократи приветствие до 2000 символов с учётом эмодзи.")
        preview = WelcomePreview(self, text)
        await i.response.edit_message(
            embed=discord.Embed(title="👋 Предпросмотр приветствия", description=text),
            view=preview,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class WelcomePreview(SafeView):
    def __init__(self, form, text):
        self.form, self.text = form, text
        super().__init__(form.wizard.bot, form.wizard.user_id, private=False)

    @discord.ui.button(label="Сохранить", style=discord.ButtonStyle.success)
    async def save(self, i, button):
        await self.form.update(i, {"welcome_text": None if self.text == WELCOME else self.text})

    @discord.ui.button(label="Изменить")
    async def edit(self, i, button):
        self.form.wizard.check(i)
        await i.response.send_modal(WelcomeForm(self.form.wizard, self.text))

    @discord.ui.button(label="Отмена")
    async def cancel(self, i, button):
        await self.form.defer_checked(i)
        await self.form.wizard.redraw(i)


class SupportForm(WizardForm, title="Переписка с поддержкой"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.channel = self.field(
            "Закрытый форум поддержки",
            channel_select([discord.ChannelType.forum], wizard.values["support_forum_id"]),
            "Отдельное обсуждение для каждого участника. Очисти поле, чтобы отключить приём.",
        )
        self.roles = self.field(
            "Кто может отвечать в ЛС",
            discord.ui.RoleSelect(
                required=False,
                min_values=0,
                max_values=10,
                default_values=[
                    discord.SelectDefaultValue(id=role, type=discord.SelectDefaultValueType.role)
                    for role in json.loads(wizard.values["support_roles"])
                ],
            ),
            "Эти роли должны иметь доступ к форуму. Префикс // оставляет заметку внутри форума.",
        )

    async def on_submit(self, interaction):
        from .modmail import support_forum

        w = self.wizard
        w.check(interaction)
        guild = interaction.guild
        channel_id = selected_channel(self.channel)
        roles = [role.id for role in self.roles.values]
        if guild.id in roles or any(guild.get_role(role_id) is None for role_id in roles):
            raise UserError("Выбери роли сервера, кроме @everyone.")
        if channel_id:
            if not w.bot.config.modmail_enabled:
                raise UserError(
                    "Включи Message Content Intent и MODMAIL_ENABLED=1, перезапусти Julian."
                )
            if not roles:
                raise UserError("Выбери хотя бы одну роль поддержки.")
            if not support_forum(guild, channel_id):
                raise UserError(
                    "Выбери закрытый форум без обязательных тегов. Julian нужны права "
                    "читать историю, отправлять сообщения и вложения, управлять обсуждениями."
                )
        await self.update(
            interaction, {"support_forum_id": channel_id, "support_roles": json.dumps(roles)}
        )


class VoiceForm(WizardForm, title="Голосовой канал событий"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.channel = self.field(
            "Голосовой канал или трибуна",
            channel_select(
                [discord.ChannelType.voice, discord.ChannelType.stage_voice],
                wizard.values["voice_channel_id"],
                required=True,
            ),
        )

    async def on_submit(self, interaction):
        await self.update(interaction, {"voice_channel_id": selected_channel(self.channel)})


class TimezoneForm(WizardForm, title="Часовой пояс сервера"):
    def __init__(self, wizard):
        super().__init__(wizard)
        self.timezone = self.field(
            "Часовой пояс",
            discord.ui.TextInput(
                default=wizard.values["timezone"],
                max_length=80,
                placeholder="Например, Москва или Europe/Berlin",
            ),
            f"Например: {EXAMPLES}",
        )

    async def on_submit(self, interaction):
        await self.update(interaction, {"timezone": str(self.timezone).strip()})


class AnnouncementForm(WizardForm, title="Анонс по умолчанию"):
    def __init__(self, wizard, post):
        super().__init__(wizard)
        self.channel = self.field(
            "Канал поста",
            channel_select(
                [discord.ChannelType.text, discord.ChannelType.news],
                (post or {}).get("channel_id"),
                required=True,
            ),
        )
        self.role = self.field(
            "Кого упомянуть",
            role_select((post or {}).get("role_id")),
            "Оставьте пустым, чтобы отправлять пост без упоминания.",
        )

    async def on_submit(self, interaction):
        wizard = self.wizard
        wizard.check(interaction)
        channel = selected_channel(self.channel)
        role = self.role.values[0].id if self.role.values else None
        await publication_destination(
            wizard.bot, interaction.guild, channel, role, actor=interaction.user
        )
        await interaction.response.defer()
        async with wizard.bot.db.transaction() as conn:
            wizard.check(interaction)
            await conn.execute(
                "INSERT INTO announcement_defaults VALUES(1,?,?) "
                "ON CONFLICT(id) DO UPDATE SET channel_id=excluded.channel_id,"
                "role_id=excluded.role_id",
                (channel, role),
            )
            await record_change(
                conn,
                wizard.user_id,
                "settings",
                "announcement.settings",
                "guild",
                interaction.guild_id,
                {"channel": channel, "role": role},
            )
        await wizard.redraw(interaction)


class ResetGroupRule(WizardForm, title="Вернуть напоминания сервера"):
    def __init__(self, wizard, group, schedules):
        super().__init__(wizard)
        self.group_id = group["id"]
        self.kind = self.field(
            "Какое правило группы убрать?",
            SearchableSelect(
                options=[
                    discord.SelectOption(label=REMINDER_TYPES[rule["kind"]], value=rule["kind"])
                    for rule in schedules
                ]
            ),
        )

    async def on_submit(self, interaction):
        wizard = self.wizard
        wizard.check(interaction)
        await self.defer_checked(interaction)
        await save_group_reminder(
            wizard.bot.db,
            interaction.guild,
            interaction.user,
            wizard.bot.config.organizer_role_id,
            wizard.bot.config.event_role_id,
            self.group_id,
            self.kind.values[0],
        )
        await wizard.redraw(interaction)


class GroupEventForm(WizardForm, title="Напоминания о событиях группы"):
    def __init__(self, wizard, group, kind, saved):
        super().__init__(wizard)
        self.title = REMINDER_TYPES[kind]
        self.group_id = group["id"]
        self.kind = kind
        self.channel = self.field(
            "Куда отправлять напоминания",
            channel_select(
                [discord.ChannelType.text, discord.ChannelType.news],
                saved.get("channel_id"),
                required=True,
            ),
            "В этом канале появятся сообщения о событиях выбранной группы.",
        )
        self.delivery = self.field(
            "Доставка",
            delivery_select(saved.get("send_dm", False)),
            "В общем канале для событий ADM отображается только тип напоминания и время.",
        )
        self.intervals = self.field(
            "За сколько напоминать",
            discord.ui.TextInput(
                required=True,
                max_length=240,
                placeholder=EXAMPLE,
                default=", ".join(str(n) + " мин" for n in json.loads(saved.get("offsets", "[]")))
                or None,
            ),
            "Числа — минуты. 0 — в момент начала. Пример: 1 день, 30, 0."
            if kind in ("discord", "internal")
            else "Числа — минуты. Пример: 1 день, 30.",
        )
        self.role = self.field(
            "Роль участников",
            role_select(saved.get("role_id")),
            (
                "Для ЛС нужны запись на событие и эта роль. Пусто — роль участия Julian."
                if kind == "discord"
                else "Для события только в календаре Julian личное напоминание получит эта роль."
            ),
        )

    async def on_submit(self, interaction):
        wizard = self.wizard
        wizard.check(interaction)
        kind = self.kind
        channel = selected_channel(self.channel)
        await self.defer_checked(interaction)
        await save_group_reminder(
            wizard.bot.db,
            interaction.guild,
            interaction.user,
            wizard.bot.config.organizer_role_id,
            wizard.bot.config.event_role_id,
            self.group_id,
            kind,
            channel_id=channel,
            offsets=event_offsets(str(self.intervals)) or (),
            role_id=self.role.values[0].id if self.role.values else None,
            send_dm=self.delivery.values == ["both"],
        )
        await wizard.redraw(interaction)
