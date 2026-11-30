import json

import discord
from discord import app_commands

from .domain import EVENT_STATES, TASK_STATES, UserError, audit, parse_time
from .ui import (
    PAGE_SIZE,
    PublicPanel,
    SafeView,
    TaskSettings,
    add_event_picker,
    calendar_embed,
    error_reply,
    escaped,
    local_date,
    organizer,
    require_organizer,
    send_month,
    send_tasks,
    stamp,
)


async def privileged(bot, interaction):
    require_organizer(bot, interaction)
    await interaction.response.defer(ephemeral=True)


async def saved(bot, interaction, text="Записал. Можно выдыхать."):
    bot.dirty = True
    await interaction.followup.send(text, ephemeral=True)


AUDIT_ACTIONS = {
    "event.create": "Создано событие",
    "event.edit": "Изменено событие",
    "event.archive": "Событие убрано в архив",
    "event.restore": "Событие восстановлено",
    "event.reopen": "Возобновлена подготовка",
    "event.announce": "Опубликован анонс в Discord",
    "task.create": "Добавлена задача",
    "task.edit": "Изменена задача",
    "task.archive": "Удалены задачи",
    "note": "Заметка",
    "discord.import": "Добавлено событие Discord",
    "discord.update": "Обновлено событие Discord",
    "discord.unavailable": "Событие завершено или удалено в Discord",
}
AUDIT_FIELDS = {
    "title": "Название",
    "group_name": "Группа",
    "starts": "Начало",
    "ends": "Конец",
    "state": "Статус",
    "status": "Статус Discord",
    "owner_id": "Ответственный",
    "owner": "Ответственный",
    "parent": "Родительская задача",
    "depends_on": "Зависит от",
    "task": "Задача",
    "tasks": "Задачи",
    "problem": "Проблема",
    "deadline": "Дедлайн",
    "reason": "Причина",
    "id": "ID Discord",
    "open_end": "Окончание не задано",
}


def audit_value(key, value):
    if value is None:
        return "не задано"
    if key in ("starts", "ends", "deadline"):
        return f"<t:{value}:f>"
    if key in ("owner", "owner_id"):
        return f"<@{value}>"
    if key == "state":
        return EVENT_STATES.get(
            value,
            {"todo": "Открыта", "doing": "В работе", "blocked": "Проблема", "done": "Готово"}.get(
                value, value
            ),
        )
    return escaped(value)


def audit_body(detail):
    if "text" in detail:
        return escaped(detail["text"])
    lines = []
    for key, value in detail.items():
        if isinstance(value, dict) and "was" in value:
            text = f"{audit_value(key, value['was'])} → {audit_value(key, value['now'])}"
        else:
            text = audit_value(key, value)
        lines.append(f"**{AUDIT_FIELDS.get(key, key)}:** {text}")
    return "\n".join(lines) or "Без дополнительных данных."


class AuditView(SafeView):
    def __init__(self, bot, user_id, event_id):
        super().__init__(bot, user_id)
        self.event_id, self.page = event_id, 0

    async def render(self):
        rows = await self.bot.db.rows(
            "SELECT * FROM audit WHERE event_id=? ORDER BY id DESC", (self.event_id,)
        )
        if not rows:
            raise UserError("Пока нечего листать. Журнал пуст.")
        total = len(rows)
        self.page = min(max(self.page, 0), total - 1)
        row = rows[self.page]
        author = f"<@{row['actor_id']}>" if row["actor_id"] else "Discord / бот"
        text = audit_body(json.loads(row["detail"]))
        embed = discord.Embed(
            title=f"Журнал #{self.event_id} · {AUDIT_ACTIONS.get(row['action'], row['action'])}",
            description=f"{author} · <t:{row['created']}:f>\n\n{text}"[:4096],
            color=0xA878FF,
        )
        embed.set_footer(text=f"{self.page + 1}/{total}")
        self.clear_items()
        for label, delta in [("←", -1), ("→", 1)]:
            button = discord.ui.Button(
                label=label,
                disabled=(delta == -1 and self.page == 0)
                or (delta == 1 and self.page + 1 >= total),
            )

            async def turn(interaction, step=delta):
                await interaction.response.defer()
                self.page += step
                await interaction.edit_original_response(embed=await self.render(), view=self)

            button.callback = turn
            self.add_item(button)
        return embed


def install_commands(bot):
    calendar = app_commands.Group(name="календарь", description="Даты событий и календарные плашки")
    event = app_commands.Group(name="событие", description="События и этапы подготовки")
    task = app_commands.Group(name="задача", description="Задачи, подзадачи и ответственные")
    journal = app_commands.Group(name="журнал", description="Заметки и история изменений")
    service = app_commands.Group(name="сервис", description="Проверка и синхронизация бота")

    @calendar.command(name="показать", description="Открыть сетку месяца для организаторов")
    async def show(interaction: discord.Interaction):
        if not organizer(bot, interaction):
            await interaction.response.defer()
            return
        await interaction.response.defer(ephemeral=True)
        await send_month(bot, interaction)

    @calendar.command(name="плашка", description="Опубликовать кнопку закрытого календаря")
    async def panel(interaction: discord.Interaction):
        await privileged(bot, interaction)
        if not isinstance(interaction.channel, discord.TextChannel):
            raise UserError("Публикуй плашку в обычном текстовом канале.")
        message = await interaction.channel.send(
            embed=discord.Embed(title="Календарь организаторов", color=0xA878FF),
            view=PublicPanel(bot),
        )
        try:
            await bot.db.write(
                "INSERT INTO panels VALUES(?,?,NULL,NULL)", (message.id, message.channel.id)
            )
        except Exception:
            await message.delete()
            raise
        await saved(bot, interaction, f"Кнопка опубликована: {message.jump_url}")

    @event.command(name="список", description="Открыть список существующих событий")
    async def event_list(interaction: discord.Interaction):
        await privileged(bot, interaction)
        view = EventsView(bot, interaction.user.id, "")
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @event.command(name="найти", description="Найти событие по части названия")
    async def event_search(interaction: discord.Interaction, название: str):
        await privileged(bot, interaction)
        view = EventsView(bot, interaction.user.id, название.strip())
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @task.command(name="список", description="Задачи и дедлайны по участнику; без участника — мои")
    async def personal_tasks(
        interaction: discord.Interaction, участник: discord.Member | None = None
    ):
        await privileged(bot, interaction)
        view = AssignedView(bot, interaction.user.id, (участник or interaction.user).id)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @calendar.command(name="убрать", description="Удалить плашку по ID её сообщения")
    async def remove_panel(interaction: discord.Interaction, сообщение: str):
        await privileged(bot, interaction)
        if not сообщение.isdecimal():
            raise UserError("Нужен ID сообщения с плашкой.")
        row = await bot.db.one("SELECT * FROM panels WHERE message_id=?", (int(сообщение),))
        if not row:
            raise UserError("Такая плашка не найдена.")
        channel = bot.get_channel(row["channel_id"]) or await bot.fetch_channel(row["channel_id"])
        try:
            await channel.get_partial_message(row["message_id"]).delete()
        except discord.NotFound:
            pass
        await bot.db.write("DELETE FROM panels WHERE message_id=?", (row["message_id"],))
        await saved(bot, interaction, "Плашку снял.")

    @event.command(name="добавить", description="Создать событие и сразу открыть его карточку")
    @app_commands.describe(
        дата="День и месяц, например 20.4",
        время="Начало, например 19:00",
        конец="Необязательно. Например 22:00. Пусто — без окончания",
    )
    async def add_event(
        interaction: discord.Interaction,
        название: str,
        дата: str,
        время: str,
        конец: str | None = None,
        группа: str = "Общее",
    ):
        await privileged(bot, interaction)
        tz = bot.config.timezone
        day = local_date(дата, tz)
        a = parse_time(f"{day} {время}", tz)
        b = parse_time(f"{day} {конец}", tz) if конец else a + 1
        eid = await bot.planner.create_event(
            название,
            a,
            b,
            группа,
            interaction.user.id,
            interaction.user.id,
            open_end=конец is None,
        )
        await send_tasks(bot, interaction, eid)

    @event.command(
        name="изменить", description="Изменить название, даты или группу внутреннего события"
    )
    async def edit_event(
        interaction: discord.Interaction,
        событие: int,
        название: str | None = None,
        начало: str | None = None,
        конец: str | None = None,
        группа: str | None = None,
    ):
        await privileged(bot, interaction)
        changes = {}
        if название is not None:
            changes["title"] = название
        if начало:
            changes["starts"] = parse_event_edit(начало, bot.config.timezone)
        if конец:
            changes["ends"] = parse_event_edit(конец, bot.config.timezone, end=True)
        if группа is not None:
            changes["group_name"] = группа
        await bot.planner.edit_event(событие, interaction.user.id, **changes)
        await saved(bot, interaction)

    @event.command(name="этап", description="Черновик → подготовка → готово → идёт → завершено")
    @app_commands.choices(
        этап=[app_commands.Choice(name=v, value=k) for k, v in EVENT_STATES.items()]
    )
    async def event_state(interaction: discord.Interaction, событие: int, этап: str):
        await privileged(bot, interaction)
        await bot.planner.edit_event(событие, interaction.user.id, state=этап)
        await saved(bot, interaction)

    @event.command(
        name="анонсировать", description="Создать нативное событие Discord с кнопкой «Интересно»"
    )
    @app_commands.describe(
        место="Место проведения или ссылка на канал; название станет видно в Событиях Discord"
    )
    async def announce(interaction: discord.Interaction, событие: int, место: str):
        await privileged(bot, interaction)
        native_id = await bot.roles.announce(событие, место, interaction.user.id)
        await saved(
            bot,
            interaction,
            f"Анонс в эфире! https://discord.com/events/{bot.config.guild_id}/{native_id}\n"
            "Теперь можно жать «Интересно».",
        )

    @event.command(
        name="назначить", description="Назначить ответственного за событие; пусто — снять"
    )
    async def event_owner(
        interaction: discord.Interaction, событие: int, участник: discord.Member | None = None
    ):
        await privileged(bot, interaction)
        await bot.planner.edit_event(
            событие, interaction.user.id, owner_id=участник.id if участник else None
        )
        await saved(bot, interaction)

    @event.command(name="убрать", description="Архивировать событие в боте; история сохраняется")
    async def archive(interaction: discord.Interaction, событие: int):
        await privileged(bot, interaction)
        await bot.planner.archive_event(событие, interaction.user.id)
        await saved(
            bot,
            interaction,
            "Событие архивировано. Нативное событие Discord и подписки не изменены.",
        )

    @event.command(name="восстановить", description="Вернуть архивированное событие в календарь")
    async def restore(interaction: discord.Interaction, событие: int):
        await privileged(bot, interaction)
        async with bot.db.transaction() as conn:
            rows = await conn.execute_fetchall(
                "SELECT id FROM events WHERE id=? AND archived=1", (событие,)
            )
            if not rows:
                raise UserError("Архивированное событие не найдено.")
            await conn.execute("UPDATE events SET archived=0 WHERE id=?", (событие,))
            await audit(conn, событие, interaction.user.id, "event.restore", {})
        await saved(bot, interaction)

    @bot.tree.command(name="чеклист", description="Интерактивный список задач и подзадач события")
    async def checklist(interaction: discord.Interaction, событие: int):
        await privileged(bot, interaction)
        await send_tasks(bot, interaction, событие)

    @task.command(name="добавить", description="Задача с ответственным, родителем или зависимостью")
    @app_commands.describe(
        родитель="ID задачи для создания подзадачи",
        зависит_от="ID задачи, которую нужно завершить первой",
    )
    async def add_task(
        interaction: discord.Interaction,
        событие: int,
        название: str,
        ответственный: discord.Member | None = None,
        родитель: int | None = None,
        зависит_от: int | None = None,
    ):
        await privileged(bot, interaction)
        tid = await bot.planner.add_task(
            событие,
            название,
            ответственный.id if ответственный else interaction.user.id,
            родитель,
            зависит_от,
            interaction.user.id,
        )
        await saved(bot, interaction, f"Закинул задачу #{tid} в список.")

    @task.command(name="статус", description="Открыта / в работе / проблема / готово")
    @app_commands.choices(
        статус=[
            app_commands.Choice(name=v, value=k)
            for k, v in {
                "todo": "Открыта",
                "doing": "В работе",
                "blocked": "Проблема",
                "done": "Готово",
            }.items()
        ]
    )
    async def task_state(
        interaction: discord.Interaction, задача: int, статус: str, причина: str | None = None
    ):
        await privileged(bot, interaction)
        await bot.planner.change_task(задача, interaction.user.id, state=статус, problem=причина)
        await saved(bot, interaction)

    @task.command(name="назначить", description="Назначить ответственного за задачу; пусто — снять")
    async def task_owner(
        interaction: discord.Interaction, задача: int, участник: discord.Member | None = None
    ):
        await privileged(bot, interaction)
        await bot.planner.change_task(
            задача, interaction.user.id, owner=участник.id if участник else None
        )
        await saved(bot, interaction)

    @task.command(name="переименовать", description="Изменить формулировку задачи")
    async def task_title(interaction: discord.Interaction, задача: int, название: str):
        await privileged(bot, interaction)
        await bot.planner.change_task(задача, interaction.user.id, title=название)
        await saved(bot, interaction)

    @task.command(name="убрать", description="Убрать задачу вместе с подзадачами, сохранив журнал")
    async def delete_task(interaction: discord.Interaction, задача: int):
        await privileged(bot, interaction)
        await bot.planner.remove_task(задача, interaction.user.id)
        await saved(bot, interaction)

    @journal.command(
        name="заметка", description="Записать заметку: автор и время сохраняются автоматически"
    )
    async def add_note(interaction: discord.Interaction, событие: int, текст: str):
        await privileged(bot, interaction)
        await bot.planner.note(событие, interaction.user.id, текст)
        await saved(bot, interaction)

    @journal.command(
        name="показать", description="Показать историю изменений и заметки, включая архив"
    )
    async def show_log(interaction: discord.Interaction, событие: int):
        await privileged(bot, interaction)
        view = AuditView(bot, interaction.user.id, событие)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @service.command(name="статус", description="Проверить права, роль и последнюю сверку подписок")
    async def status(interaction: discord.Interaction):
        await privileged(bot, interaction)
        issue = "Права роли в порядке"
        try:
            bot.roles.role(interaction.guild)
        except RuntimeError as exc:
            issue = str(exc)
        success = bot.roles.last_success
        last = f"<t:{success}:R>" if success else "ещё не было"
        await interaction.followup.send(
            f"{issue}\nПоследняя успешная сверка: {last}\n"
            f"Ошибка: {escaped(bot.roles.last_error or 'нет')[:900]}\n"
            f"Плашек: {len(await bot.db.rows('SELECT message_id FROM panels'))}",
            ephemeral=True,
        )

    @service.command(
        name="сверить", description="Перечитать подписки Discord и исправить роль Ивентовый"
    )
    @app_commands.checks.cooldown(1, 60, key=lambda i: i.guild_id)
    async def reconcile(interaction: discord.Interaction):
        await privileged(bot, interaction)
        success = await bot.roles.reconcile()
        await interaction.followup.send(
            "Сверка завершена."
            if success
            else "Сверка отложена или не удалась. Подробности: /сервис статус.",
            ephemeral=True,
        )

    @bot.tree.command(
        name="помощь", description="Как пользоваться календарём и подготовкой событий"
    )
    async def help_command(interaction: discord.Interaction):
        await interaction.response.send_message(
            "**«Ивентовый»** выдаю за «Интересно» в событии Discord.\n"
            "**Организаторы:** /календарь показать, /событие список, /событие найти.\n"
            "**Новое событие:** /событие добавить. Дата 20.4, время 19:00.\n"
            "**Задачи:** /чеклист → «Добавить задачу». Назначь человека, дедлайн и пинг там же.\n"
            "**История:** /журнал заметка и /журнал показать.",
            ephemeral=True,
        )

    for group in (calendar, event, task, journal, service):
        bot.tree.add_command(group)

    @bot.tree.error
    async def on_error(interaction, error):
        error = getattr(error, "original", error)
        if isinstance(error, app_commands.CommandOnCooldown):
            error = UserError(f"Подожди {error.retry_after:.0f} секунд перед повторной сверкой.")
        await error_reply(interaction, error)


class ResultsView(SafeView):
    def __init__(self, bot, user_id):
        super().__init__(bot, user_id)
        self.page = 0

    def page_controls(self, total):
        for label, step in [("‹", -1), ("›", 1)]:
            button = discord.ui.Button(
                label=label, row=1, disabled=not 0 <= self.page + step < total
            )

            async def turn(interaction, offset=step):
                await interaction.response.defer()
                self.page += offset
                await interaction.edit_original_response(embed=await self.render(), view=self)

            button.callback = turn
            self.add_item(button)


class EventsView(ResultsView):
    def __init__(self, bot, user_id, query):
        super().__init__(bot, user_id)
        self.query = query.casefold()

    async def render(self):
        rows = await self.bot.db.rows("SELECT * FROM events WHERE archived=0 ORDER BY starts,id")
        rows = [r for r in rows if self.query in r["title"].casefold()]
        embed, self.page, total = calendar_embed(
            rows, self.bot.config.timezone, private=True, page=self.page
        )
        embed.title = "Поиск событий" if self.query else "Все события"
        if not rows:
            embed.description = "Ничего не нашёл. Может, название было чуть другим?"
        self.clear_items()
        add_event_picker(self, rows[self.page * PAGE_SIZE : (self.page + 1) * PAGE_SIZE])
        self.page_controls(total)
        return embed


class AssignedView(ResultsView):
    def __init__(self, bot, user_id, owner_id):
        super().__init__(bot, user_id)
        self.owner_id = owner_id

    async def render(self):
        rows = await self.bot.db.rows(
            "SELECT t.*, e.title AS event_title FROM tasks t JOIN events e ON e.id=t.event_id "
            "WHERE t.owner_id=? AND t.archived=0 AND e.archived=0 "
            "ORDER BY t.state='done', t.deadline IS NULL, t.deadline, t.id",
            (self.owner_id,),
        )
        total = max(1, (len(rows) + 7) // 8)
        self.page = max(0, min(self.page, total - 1))
        shown = rows[self.page * 8 : (self.page + 1) * 8]
        tz = self.bot.config.timezone
        embed = discord.Embed(
            title="Назначенные задачи", description=f"<@{self.owner_id}>", color=0xA878FF
        )
        for task in shown:
            deadline = stamp(task["deadline"], tz) if task["deadline"] is not None else "не задан"
            embed.add_field(
                name=f"{TASK_STATES[task['state']]} {task['title']}",
                value=f"{escaped(task['event_title'])} · дедлайн {deadline}",
                inline=False,
            )
        if not shown:
            embed.description += "\nЗадач пока ноль. Редкий момент."
        embed.set_footer(text=f"{self.page + 1}/{total} · задач {len(rows)}")
        self.clear_items()
        if shown:
            picker = discord.ui.Select(
                placeholder="Открыть задачу",
                row=0,
                options=[
                    discord.SelectOption(
                        label=t["title"][:100],
                        value=str(t["id"]),
                        description=t["event_title"][:100],
                    )
                    for t in shown
                ],
            )

            async def choose(interaction):
                await interaction.response.defer(ephemeral=True, thinking=True)
                view = TaskSettings(self.bot, interaction.user.id, int(picker.values[0]))
                await interaction.followup.send(
                    embed=await view.render(), view=view, ephemeral=True
                )

            picker.callback = choose
            self.add_item(picker)
        self.page_controls(total)
        return embed


def parse_event_edit(value, tz, *, end=False):
    date, _, clock = value.strip().partition(" ")
    if "." in date and "-" not in date:
        value = f"{local_date(date, tz)} {clock}" if clock else str(local_date(date, tz))
    return parse_time(value, tz, end_of_day=end)
