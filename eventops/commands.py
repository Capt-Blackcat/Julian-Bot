from datetime import datetime

import discord
from discord import app_commands

from .domain import EVENT_STATES, TASK_STATE_LABELS, TASK_STATES, UserError, audit
from .help import HelpView
from .ui import (
    AuditView,
    CalendarLauncher,
    EventFieldsModal,
    ResultsView,
    TaskSettings,
    TaskView,
    error_reply,
    escaped,
    event_number,
    matching_events,
    organizer,
    parse_deadline,
    parse_event_datetime,
    publish_event,
    require_organizer,
    send_event_list,
    send_month,
    send_tasks,
    stamp,
)


async def privileged(bot, interaction):
    require_organizer(bot, interaction)
    await interaction.response.defer(ephemeral=True)


async def saved(interaction, text="Записал. Можно выдыхать."):
    await interaction.followup.send(text, ephemeral=True)


def install_commands(bot):
    calendar = app_commands.Group(name="календарь", description="Даты событий и календарные плашки")
    event = app_commands.Group(name="событие", description="События и этапы подготовки")
    task = app_commands.Group(name="задача", description="Задачи, подзадачи и ответственные")
    journal = app_commands.Group(name="журнал", description="Заметки и история изменений")
    service = app_commands.Group(name="сервис", description="Проверка и синхронизация бота")

    @calendar.command(name="показать", description="Открыть сетку месяца для организаторов")
    async def show(interaction: discord.Interaction):
        await privileged(bot, interaction)
        await send_month(bot, interaction)

    @calendar.command(name="плашка", description="Получить личную кнопку открытия календаря")
    async def panel(interaction: discord.Interaction):
        require_organizer(bot, interaction)
        await interaction.response.send_message(
            embed=discord.Embed(title="Календарь организаторов", color=0xA878FF),
            view=CalendarLauncher(bot, interaction.user.id),
            ephemeral=True,
        )

    @event.command(name="список", description="Открыть список существующих событий")
    async def event_list(interaction: discord.Interaction):
        await privileged(bot, interaction)
        await send_event_list(bot, interaction)

    @event.command(name="найти", description="Найти событие по части названия")
    async def event_search(interaction: discord.Interaction, название: str):
        await privileged(bot, interaction)
        await send_event_list(bot, interaction, название.strip())

    @task.command(name="список", description="Задачи и дедлайны по участнику; без участника — мои")
    async def personal_tasks(
        interaction: discord.Interaction, участник: discord.Member | None = None
    ):
        await privileged(bot, interaction)
        view = AssignedView(bot, interaction.user.id, (участник or interaction.user).id)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @calendar.command(name="убрать", description="Удалить старую общую плашку по ID сообщения")
    async def remove_panel(interaction: discord.Interaction, сообщение: str):
        await privileged(bot, interaction)
        if not сообщение.isdecimal():
            raise UserError("Нужен ID сообщения с плашкой.")
        row = await bot.db.one("SELECT * FROM panels WHERE message_id=?", (int(сообщение),))
        if not row:
            raise UserError("Такая плашка не найдена.")
        try:
            channel = bot.get_channel(row["channel_id"]) or await bot.fetch_channel(
                row["channel_id"]
            )
            await channel.get_partial_message(row["message_id"]).delete()
        except discord.NotFound:
            pass
        await bot.db.write("DELETE FROM panels WHERE message_id=?", (row["message_id"],))
        await saved(interaction, "Плашку снял.")

    @event.command(name="добавить", description="Создать событие и сразу открыть его карточку")
    @app_commands.describe(
        дата="Например 20.4. Для внутреннего проекта оставь пустым.",
        время="Начало, например 19:00. Для внутреннего проекта оставь пустым.",
        конец="Например 22:00 или 21.4 01:00. Пусто — без окончания",
        описание="Описание из календаря перейдёт в Discord при публикации",
        дедлайн="Срок выполнения, например 21.4 или 21.4 19:00",
    )
    async def add_event(
        interaction: discord.Interaction,
        название: str,
        дата: str | None = None,
        время: str | None = None,
        конец: str | None = None,
        группа: str = "Общее",
        описание: str | None = None,
        дедлайн: str | None = None,
    ):
        await privileged(bot, interaction)
        tz = bot.config.timezone
        day, clock = (
            value.strip() if value and value.strip() != "-" else "" for value in (дата, время)
        )
        if bool(day) != bool(clock):
            raise UserError(
                "Для начала нужны и дата, и время. Если нужен только срок, укажи дедлайн."
            )
        start = parse_event_datetime(f"{day} {clock}", tz)
        start_day = datetime.fromtimestamp(start, tz).date() if start is not None else None
        end = parse_event_datetime(конец or "", tz, end=True, default_day=start_day)
        eid = await bot.planner.create_event(
            название,
            start,
            end,
            группа,
            interaction.user.id,
            interaction.user.id,
            description=описание or "",
            deadline=parse_deadline(дедлайн or "", tz),
        )
        await send_tasks(bot, interaction, eid)

    @event.command(
        name="изменить", description="Открыть редактор события или изменить поля прямо командой"
    )
    @app_commands.describe(
        событие="Номер из карточки. Если поля правки пустые, откроется форма.",
        начало="Дата и время, например 20.4 19:00. Введи - для снятия расписания",
        конец="Например 21.4 01:00. Введи - для снятия окончания",
        описание="Введи - для очистки описания при правке командой",
        дедлайн="Срок выполнения. Введи - для снятия дедлайна",
    )
    async def edit_event(
        interaction: discord.Interaction,
        событие: int,
        название: str | None = None,
        начало: str | None = None,
        конец: str | None = None,
        группа: str | None = None,
        описание: str | None = None,
        дедлайн: str | None = None,
    ):
        require_organizer(bot, interaction)
        changes = {}
        if название is not None:
            changes["title"] = название
        if начало is not None:
            changes["starts"] = parse_event_datetime(начало, bot.config.timezone)
        if конец is not None:
            changes["ends"] = parse_event_datetime(конец, bot.config.timezone, end=True)
        if группа is not None:
            changes["group_name"] = группа
        if описание is not None:
            changes["description"] = "" if описание.strip() == "-" else описание
        if дедлайн is not None:
            changes["deadline"] = parse_deadline(дедлайн, bot.config.timezone)
        if not changes:
            current = await bot.planner.event(событие)
            if not current:
                raise UserError("Событие не найдено или архивировано.")
            view = TaskView(bot, interaction.user.id, событие)
            await interaction.response.send_modal(EventFieldsModal(view, current))
            return
        await interaction.response.defer(ephemeral=True)
        await bot.roles.edit_calendar_event(событие, interaction.user.id, **changes)
        await saved(interaction, "Событие обновлено.")

    @event.command(name="этап", description="Черновик → подготовка → готово → идёт → завершено")
    @app_commands.choices(
        этап=[app_commands.Choice(name=v, value=k) for k, v in EVENT_STATES.items()]
    )
    async def event_state(interaction: discord.Interaction, событие: int, этап: str):
        await privileged(bot, interaction)
        await bot.planner.edit_event(событие, interaction.user.id, state=этап)
        await saved(interaction)

    @event.command(
        name="анонсировать", description="Создать нативное событие Discord с кнопкой «Интересно»"
    )
    @app_commands.describe(
        место="Место или ссылка для внешнего события",
        канал="Голосовой канал для этой публикации",
        обложка="Файл PNG, JPEG, GIF или WebP до 8 МиБ",
    )
    async def announce(
        interaction: discord.Interaction,
        событие: int,
        место: str | None = None,
        канал: discord.VoiceChannel | None = None,
        обложка: discord.Attachment | None = None,
    ):
        await privileged(bot, interaction)
        message = await publish_event(
            bot,
            interaction,
            событие,
            channel_id=канал.id if канал else None,
            location=место,
            cover=обложка,
        )
        await saved(interaction, message)

    @event.command(name="настройки", description="Показать или изменить настройки публикации")
    @app_commands.describe(
        канал="Голосовой канал по умолчанию",
        место="Внешнее место или ссылка. Введи - для сброса места и канала",
        длительность="Минуты для событий без окончания. 0 — сбросить длительность",
        сброс="Очистить все настройки публикации",
    )
    async def announcement_defaults(
        interaction: discord.Interaction,
        канал: discord.VoiceChannel | None = None,
        место: str | None = None,
        длительность: int | None = None,
        сброс: bool = False,
    ):
        await privileged(bot, interaction)
        if сброс or any(value is not None for value in (канал, место, длительность)):
            await bot.planner.set_announcement_defaults(
                channel_id=канал.id if канал else None,
                location=место,
                duration=длительность,
                reset=сброс,
            )
        defaults = await bot.planner.announcement_defaults()
        if channel_id := defaults["voice_channel_id"]:
            venue = f"<#{channel_id}>"
        elif defaults["location"]:
            venue = escaped(defaults["location"])
        else:
            venue = "выбирается при публикации"
        minutes = defaults["duration_minutes"]
        await interaction.followup.send(
            "**Настройки публикации**\n"
            f"Канал или место · {venue}\n"
            f"Длительность · {f'{minutes} мин' if minutes else 'по календарю'}",
            ephemeral=True,
        )

    @event.command(
        name="назначить", description="Назначить одного ведущего события. Пусто — снять всех."
    )
    async def event_owner(
        interaction: discord.Interaction, событие: int, участник: discord.Member | None = None
    ):
        await privileged(bot, interaction)
        await bot.planner.edit_event(
            событие, interaction.user.id, owner_id=участник.id if участник else None
        )
        await saved(interaction)

    @event.command(name="убрать", description="Архивировать событие в боте; история сохраняется")
    async def archive(interaction: discord.Interaction, событие: int):
        await privileged(bot, interaction)
        await bot.planner.archive_event(событие, interaction.user.id)
        await saved(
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
        await saved(interaction)

    @bot.tree.command(name="чеклист", description="Открыть задачи события или список всех событий")
    @app_commands.describe(
        событие="Название или номер. Оставь пустым, чтобы посмотреть весь список."
    )
    async def checklist(interaction: discord.Interaction, событие: str | None = None):
        await privileged(bot, interaction)
        query = (событие or "").strip()
        if not query:
            await send_event_list(bot, interaction)
            return
        event_id = event_number(query)
        if event_id is not None and await bot.planner.event(event_id):
            await send_tasks(bot, interaction, event_id)
            return
        matches = await matching_events(bot, query)
        exact = [row for row in matches if row["title"].casefold() == query.casefold()]
        if len(exact or matches) == 1:
            await send_tasks(bot, interaction, (exact or matches)[0]["id"])
        else:
            await send_event_list(bot, interaction, query)

    @checklist.autocomplete("событие")
    async def suggest_event(interaction: discord.Interaction, current: str):
        if not organizer(bot, interaction):
            return []
        rows = await matching_events(bot, current)
        return [
            app_commands.Choice(name=f"#{row['id']} · {row['title']}"[:100], value=f"#{row['id']}")
            for row in rows[:25]
        ]

    @task.command(name="добавить", description="Задача с ответственным, родителем или зависимостью")
    @app_commands.describe(
        родитель="ID задачи для создания подзадачи",
        зависит_от="ID задачи, которую нужно завершить первой",
        описание="Подробности или готовый результат",
        дедлайн="Дата и время, например 20.4 19:00",
    )
    async def add_task(
        interaction: discord.Interaction,
        событие: int,
        название: str,
        ответственный: discord.Member | None = None,
        родитель: int | None = None,
        зависит_от: int | None = None,
        описание: str | None = None,
        дедлайн: str | None = None,
    ):
        await privileged(bot, interaction)
        tid = await bot.planner.add_task(
            событие,
            название,
            ответственный.id if ответственный else interaction.user.id,
            родитель,
            зависит_от,
            interaction.user.id,
            description=описание or "",
            deadline=parse_deadline(дедлайн or "", bot.config.timezone),
        )
        await saved(interaction, f"Закинул задачу #{tid} в список.")

    @task.command(name="статус", description="В очереди / в работе / проблема / готово")
    @app_commands.choices(
        статус=[app_commands.Choice(name=v, value=k) for k, v in TASK_STATE_LABELS.items()]
    )
    async def task_state(
        interaction: discord.Interaction, задача: int, статус: str, причина: str | None = None
    ):
        await privileged(bot, interaction)
        await bot.planner.change_task(задача, interaction.user.id, state=статус, problem=причина)
        await saved(interaction)

    @task.command(
        name="назначить",
        description="Заменить ответственных одним участником. Пусто — снять всех.",
    )
    async def task_owner(
        interaction: discord.Interaction, задача: int, участник: discord.Member | None = None
    ):
        await privileged(bot, interaction)
        await bot.planner.change_task(
            задача, interaction.user.id, owner=участник.id if участник else None
        )
        await saved(interaction)

    @task.command(name="переименовать", description="Изменить формулировку задачи")
    async def task_title(interaction: discord.Interaction, задача: int, название: str):
        await privileged(bot, interaction)
        await bot.planner.change_task(задача, interaction.user.id, title=название)
        await saved(interaction)

    @task.command(name="убрать", description="Убрать задачу вместе с подзадачами, сохранив журнал")
    async def delete_task(interaction: discord.Interaction, задача: int):
        await privileged(bot, interaction)
        await bot.planner.remove_task(задача, interaction.user.id)
        await saved(interaction)

    @journal.command(
        name="заметка", description="Записать заметку: автор и время сохраняются автоматически"
    )
    @app_commands.describe(задача="Номер задачи. Пустое поле — заметка ко всему событию.")
    async def add_note(
        interaction: discord.Interaction, событие: int, текст: str, задача: int | None = None
    ):
        await privileged(bot, interaction)
        await bot.planner.note(событие, interaction.user.id, текст, task_id=задача)
        await saved(interaction)

    @journal.command(
        name="показать", description="Показать историю изменений и заметки, включая архив"
    )
    @app_commands.describe(задача="Номер задачи, если нужна только её история.")
    async def show_log(interaction: discord.Interaction, событие: int, задача: int | None = None):
        await privileged(bot, interaction)
        if задача is not None and not await bot.db.one(
            "SELECT id FROM tasks WHERE id=? AND event_id=?", (задача, событие)
        ):
            raise UserError("Не нашёл эту задачу в указанном событии.")
        view = AuditView(bot, interaction.user.id, событие, task_id=задача)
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
            f"Старых общих плашек: {len(await bot.db.rows('SELECT message_id FROM panels'))}",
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

    async def help_command(interaction: discord.Interaction):
        view = HelpView(bot, interaction.user.id)
        embed = view.render(interaction)
        await interaction.response.send_message(
            embed=embed,
            view=view if view.children else discord.utils.MISSING,
            ephemeral=True,
        )

    for name in ("помощь", "help"):
        bot.tree.command(name=name, description="Все команды и порядок работы")(help_command)

    for group in (calendar, event, task, journal, service):
        bot.tree.add_command(group)

    @bot.tree.error
    async def on_error(interaction, error):
        error = getattr(error, "original", error)
        if isinstance(error, app_commands.CommandOnCooldown):
            error = UserError(f"Подожди {error.retry_after:.0f} секунд перед повторной сверкой.")
        await error_reply(interaction, error)


class AssignedView(ResultsView):
    def __init__(self, bot, user_id, owner_id):
        super().__init__(bot, user_id)
        self.owner_id = owner_id

    async def render(self):
        rows = await self.bot.planner.assigned_tasks(self.owner_id)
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
