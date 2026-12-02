from datetime import datetime
from typing import Literal

import discord
from discord import app_commands

from .access import require_owner
from .community_commands import install_community_commands
from .domain import TASK_STATES, UserError, audit, group_key
from .help import HelpView
from .notifications import REMINDER_OFFSETS, REMINDER_TYPES, destination, post_preferences
from .settings import install_setup
from .ui import (
    AuditView,
    CalendarLauncher,
    EventsView,
    GroupsView,
    PublishConfirmation,
    ReminderSettingsModal,
    ResultsView,
    TaskSettings,
    error_reply,
    escaped,
    event_number,
    matching_events,
    organizer,
    parse_deadline,
    parse_event_datetime,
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


def confirmation_required(value):
    if not value:
        raise UserError("Для выполнения укажи «подтвердить: Да».")


def install_commands(bot):
    disabled = discord.Permissions.none()
    calendar = app_commands.Group(
        name="календарь", description="Даты событий", default_permissions=disabled
    )
    event = app_commands.Group(name="событие", description="События", default_permissions=disabled)
    task = app_commands.Group(name="задача", description="Задачи", default_permissions=disabled)
    journal = app_commands.Group(name="журнал", description="Заметки", default_permissions=disabled)
    service = app_commands.Group(name="сервис", description="Сверка", default_permissions=disabled)
    group = app_commands.Group(name="группа", description="Группы", default_permissions=disabled)
    remind = app_commands.Group(
        name="напоминания", description="Настройки уведомлений", default_permissions=disabled
    )
    reminder_choices = [
        app_commands.Choice(name=label, value=key) for key, label in REMINDER_TYPES.items()
    ]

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

    @group.command(name="показать", description="Открыть группу или список групп")
    async def show_group(interaction: discord.Interaction, группа: str | None = None):
        await privileged(bot, interaction)
        user_id = interaction.user.id
        menu = GroupsView(bot, user_id)
        view = menu
        if группа:
            entry = await bot.planner.group(группа)
            view = EventsView(bot, user_id, "", group=entry, return_to=menu)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @group.command(name="добавить", description="Создать группу событий")
    async def add_group(
        interaction: discord.Interaction,
        название: str,
        сторона: Literal["ADM", "MEM"],
        импорт_discord: bool = False,
    ):
        await privileged(bot, interaction)
        entry = await bot.planner.add_group(
            название, сторона, actor=interaction.user.id, native_import=импорт_discord
        )
        await saved(interaction, f"Группа **{escaped(entry['name'])}** доступна.")

    @group.command(name="переименовать", description="Изменить название группы")
    async def rename_group(interaction: discord.Interaction, группа: str, название: str):
        await privileged(bot, interaction)
        entry = await bot.planner.group(группа)
        name = await bot.planner.rename_group(entry["id"], название, actor=interaction.user.id)
        await saved(interaction, f"Группа переименована в **{escaped(name)}**.")

    @group.command(name="удалить", description="Удалить группу. Её события остаются в списке")
    async def delete_group(interaction: discord.Interaction, группа: str, подтвердить: bool):
        await privileged(bot, interaction)
        confirmation_required(подтвердить)
        entry = await bot.planner.group(группа)
        await bot.planner.delete_group(entry["id"], actor=interaction.user.id)
        await saved(interaction, f"Группа **{escaped(entry['name'])}** удалена.")

    @group.command(name="перенести", description="Перенести событие между двумя группами")
    async def move_event(
        interaction: discord.Interaction, событие: int, из_группы: str, в_группу: str
    ):
        await privileged(bot, interaction)
        source = await bot.planner.group(из_группы)
        target = await bot.planner.group(в_группу)
        if source["id"] == target["id"]:
            raise UserError("Выбери две разные группы.")
        await bot.planner.change_event_groups(
            событие, interaction.user.id, add=(target["id"],), remove=(source["id"],), moving=True
        )
        await saved(interaction, f"Событие #{событие} перенесено в **{escaped(target['name'])}**.")

    @task.command(name="список", description="Задачи и дедлайны по участнику; без участника — мои")
    async def personal_tasks(
        interaction: discord.Interaction, участник: discord.Member | None = None
    ):
        await privileged(bot, interaction)
        view = AssignedView(bot, interaction.user.id, (участник or interaction.user).id)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @task.command(name="открыть", description="Открыть задачу или подзадачу по номеру")
    async def open_task(interaction: discord.Interaction, задача: int):
        await privileged(bot, interaction)
        view = TaskSettings(bot, interaction.user.id, задача)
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
        группа="Выбери существующую группу события.",
    )
    async def add_event(
        interaction: discord.Interaction,
        название: str,
        группа: str,
        дата: str | None = None,
        время: str | None = None,
        конец: str | None = None,
        описание: str | None = None,
        дедлайн: str | None = None,
    ):
        await privileged(bot, interaction)
        tz = bot.config.timezone
        day, clock = (
            value.strip() if value and value.strip() != "-" else "" for value in (дата, время)
        )
        if day and not clock:
            clock = getattr(bot.config, "default_time", None) or ""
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

    @add_event.autocomplete("группа")
    @show_group.autocomplete("группа")
    @rename_group.autocomplete("группа")
    @delete_group.autocomplete("группа")
    @move_event.autocomplete("из_группы")
    @move_event.autocomplete("в_группу")
    async def suggest_groups(interaction: discord.Interaction, current: str):
        if not organizer(bot, interaction):
            return []
        key = group_key(current)
        rows = await bot.planner.groups()
        names = [row["name"] for row in rows if key in group_key(row["name"])]
        return [app_commands.Choice(name=name[:100], value=name[:100]) for name in names[:25]]

    @event.command(
        name="анонсировать", description="Создать нативное событие Discord с кнопкой «Интересно»"
    )
    @app_commands.describe(
        место="Место или ссылка для внешнего события",
        канал="Голосовой канал для этой публикации",
        обложка="Файл PNG, JPEG, GIF или WebP до 8 МиБ",
        пост_канал="Текстовый канал для поста. Можно взять из настроек.",
        пост_роль="Роль для упоминания в посте. Можно взять из настроек.",
    )
    async def announce(
        interaction: discord.Interaction,
        событие: int,
        место: str | None = None,
        канал: discord.VoiceChannel | None = None,
        обложка: discord.Attachment | None = None,
        пост_канал: discord.TextChannel | None = None,
        пост_роль: discord.Role | None = None,
    ):
        await privileged(bot, interaction)
        entry = await bot.planner.event(событие)
        if not entry:
            raise UserError("Событие не найдено или архивировано.")
        voice_id = (
            канал.id
            if канал
            else (None if место else getattr(bot.config, "voice_channel_id", None))
        )
        bot.roles.publication_options(entry, место, interaction.user.id, voice_id)
        post = await post_preferences(
            bot.db,
            channel_id=пост_канал.id if пост_канал else None,
            role_id=пост_роль.id if пост_роль else None,
        )
        if None in post:
            raise UserError("При первой публикации выбери пост_канал и пост_роль.")
        destination(interaction.guild, *post, actor=interaction.user)
        view = PublishConfirmation(
            bot,
            interaction.user.id,
            entry,
            voice_id=voice_id,
            location=место,
            cover=обложка,
            post=post,
        )
        await interaction.followup.send(embed=view.render(), view=view, ephemeral=True)

    @event.command(name="настройки_поста", description="Показать или изменить канал и роль анонса")
    async def announcement_settings(
        interaction: discord.Interaction,
        канал: discord.TextChannel | None = None,
        роль: discord.Role | None = None,
    ):
        await privileged(bot, interaction)
        channel_id, role_id = await post_preferences(
            bot.db, channel_id=канал.id if канал else None, role_id=роль.id if роль else None
        )
        if channel_id is None or role_id is None:
            raise UserError("Канал и роль поста можно задать здесь или при первом анонсе.")
        if канал or роль:
            destination(interaction.guild, channel_id, role_id, actor=interaction.user)
            await bot.db.write(
                "INSERT INTO announcement_defaults(id,channel_id,role_id) VALUES(1,?,?) "
                "ON CONFLICT(id) DO UPDATE SET channel_id=excluded.channel_id,"
                "role_id=excluded.role_id",
                (channel_id, role_id),
            )
        await saved(interaction, f"Пост-анонс в <#{channel_id}> с упоминанием <@&{role_id}>.")

    @event.command(name="удалить", description="Убрать неопубликованное событие в архив")
    async def delete_event(interaction: discord.Interaction, событие: int, подтвердить: bool):
        await privileged(bot, interaction)
        confirmation_required(подтвердить)
        await bot.planner.archive_event(событие, interaction.user.id, unpublished_only=True)
        await saved(interaction, f"Событие #{событие} в архиве.")

    @event.command(name="отменить", description="Отменить событие и его напоминания")
    async def cancel_event(interaction: discord.Interaction, событие: int, подтвердить: bool):
        await privileged(bot, interaction)
        confirmation_required(подтвердить)
        await bot.roles.cancel_event(событие, interaction.user.id)
        await saved(interaction, "Событие отменено.")

    @event.command(name="восстановить", description="Вернуть архивированное событие в календарь")
    async def restore(interaction: discord.Interaction, событие: int):
        require_owner(bot, interaction)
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

    @event.command(name="открыть", description="Открыть событие по названию или номеру")
    @app_commands.describe(
        событие="Название или номер. Оставь пустым, чтобы посмотреть весь список."
    )
    async def open_event(interaction: discord.Interaction, событие: str | None = None):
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

    @open_event.autocomplete("событие")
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
        await saved(
            interaction, f"Закинул задачу #{tid} в список.\nКто назначил · <@{interaction.user.id}>"
        )

    @task.command(name="удалить", description="Архивировать задачу вместе с подзадачами")
    async def delete_task(interaction: discord.Interaction, задача: int, подтвердить: bool):
        await privileged(bot, interaction)
        confirmation_required(подтвердить)
        await bot.planner.remove_task(задача, interaction.user.id)
        await saved(interaction, f"Задача #{задача} в архиве.")

    @journal.command(name="удалить_заметку", description="Удалить заметку, оставленную в журнале")
    async def delete_note(interaction: discord.Interaction, заметка: int, подтвердить: bool):
        await privileged(bot, interaction)
        confirmation_required(подтвердить)
        await bot.planner.delete_note(заметка, interaction.user.id)
        await saved(interaction, f"Заметка #{заметка} удалена.")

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

    @remind.command(name="настроить", description="Выбрать интервалы, канал и упоминания")
    @app_commands.choices(тип=reminder_choices)
    async def configure_reminders(interaction: discord.Interaction, тип: str):
        require_organizer(bot, interaction)
        settings = await bot.notifier.settings(тип)
        await interaction.response.send_modal(
            ReminderSettingsModal(bot, interaction.user.id, тип, settings)
        )

    @remind.command(
        name="отключить", description="Отключить внутренние напоминания выбранного типа"
    )
    @app_commands.choices(тип=[choice for choice in reminder_choices if choice.value != "discord"])
    async def disable_reminders(interaction: discord.Interaction, тип: str):
        await privileged(bot, interaction)
        await bot.notifier.disable(тип)
        await saved(interaction, "Напоминания этого типа отключены.")

    @remind.command(name="показать", description="Показать интервалы, каналы и получателей")
    async def show_reminders(interaction: discord.Interaction):
        await privileged(bot, interaction)
        embed = discord.Embed(title="Напоминания", color=0xA878FF)
        for kind, label in REMINDER_TYPES.items():
            settings = await bot.notifier.settings(kind)
            if not settings["offsets"]:
                embed.add_field(name=label, value="Выключены", inline=False)
                continue
            intervals = ", ".join(REMINDER_OFFSETS[offset] for offset in settings["offsets"])
            channel = f"<#{settings['channel_id']}>" if settings["channel_id"] else "канал поста"
            role_id = bot.config.event_role_id if kind == "discord" else settings["role_id"]
            mentions = [f"<@&{role_id}>"] if role_id else []
            if settings["user_id"]:
                mentions.append(f"<@{settings['user_id']}>")
            if not mentions and kind == "task_deadline":
                mentions.append("ответственные и создатель задачи")
            embed.add_field(
                name=label,
                value=f"{intervals} · {channel}\nУпоминания · {', '.join(mentions) or 'пусто'}",
                inline=False,
            )
        await interaction.followup.send(embed=embed, ephemeral=True)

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
        pending = await bot.db.one(
            "SELECT count(*) AS total FROM event_announcements WHERE status='pending'"
        )
        unconfirmed = await bot.db.one(
            "SELECT count(*) AS total FROM event_announcements "
            "WHERE status IN ('sending','uncertain')"
        )
        community = await bot.db.one("SELECT * FROM settings WHERE id=1")
        delivery = await bot.db.one(
            "SELECT count(*) FILTER(WHERE status='queued') AS queued, "
            "count(*) FILTER(WHERE status='uncertain') AS uncertain "
            "FROM jobs"
        )
        setup = (
            f"Роль <@&{community['restriction_role']}> · Отзывы <#{community['feedback_channel']}>"
            if community
            else "владелец сервера может подключить через /сервис сообщество"
        )
        await interaction.followup.send(
            f"{issue}\nПоследняя успешная сверка: {last}\n"
            f"Ошибка: {escaped(bot.roles.last_error or 'нет')[:900]}\n"
            f"Посты в очереди · {pending['total']}. Без подтверждения · {unconfirmed['total']}\n"
            f"Старых общих плашек: {len(await bot.db.rows('SELECT message_id FROM panels'))}\n"
            f"Сообщество · {setup}\n"
            f"Сообщения сообщества в очереди · {delivery['queued']}, "
            f"без подтверждения · {delivery['uncertain']}",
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

    for command_group in (calendar, event, task, journal, service, group, remind):
        bot.tree.add_command(command_group)

    org = app_commands.Group(
        name="орг", description="Работа организатора", default_permissions=disabled
    )
    org.command(name="события", description="Открыть события и задачи события")(event_list.callback)
    org.command(name="группы", description="Открыть группы событий")(show_group.callback)
    org.command(name="задачи", description="Посмотреть задачи по ответственному")(
        personal_tasks.callback
    )
    org.command(name="календарь", description="Открыть календарь организатора")(show.callback)

    @org.command(name="помощь", description="Справка организатора и участника")
    async def org_help(interaction: discord.Interaction):
        require_organizer(bot, interaction)
        await help_command(interaction)

    install_setup(bot, org)
    bot.tree.add_command(org)
    install_community_commands(bot, event, service)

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
            assigner = (
                f"<@{task['assigned_by']}>" if task["assigned_by"] is not None else "Нет записи"
            )
            embed.add_field(
                name=f"{TASK_STATES[task['state']]} {task['title']}",
                value=(
                    f"{escaped(task['event_title'])} · дедлайн {deadline}\n"
                    f"Кто назначил · {assigner}"
                ),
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
