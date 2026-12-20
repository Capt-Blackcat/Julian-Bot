from typing import Literal

import discord
from discord import app_commands

from .access import require_home, require_setup
from .community_commands import install_community_commands
from .deliveries import install_delivery
from .domain import TASK_STATE_LABELS, UserError, active_task, group_key, task_stage
from .help import HelpView, MemberHelpView
from .notifications import (
    REMINDER_TYPES,
    discord_event_url,
    event_offsets,
    post_preferences,
    publication_destination,
)
from .reminder_intervals import format_offsets
from .select_search import SearchableSelect
from .settings import install_setup
from .ui import (
    EventsView,
    GroupsView,
    PublishConfirmation,
    ReminderSettingsModal,
    ResultsView,
    TaskSettings,
    add_back_button,
    display_people,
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


async def saved(interaction, text="Сохранено."):
    await interaction.followup.send(text, ephemeral=True)


def confirmation_required(value):
    if not value:
        raise UserError("Для выполнения укажи «подтвердить: Да».")


def install_commands(bot):
    disabled = discord.Permissions.none()
    event = app_commands.Group(name="событие", description="События", default_permissions=disabled)
    task = app_commands.Group(name="задача", description="Задачи", default_permissions=disabled)
    service = app_commands.Group(name="сервис", description="Сверка", default_permissions=disabled)
    group = app_commands.Group(name="группа", description="Группы", default_permissions=disabled)
    remind = app_commands.Group(
        name="напоминания", description="Настройки уведомлений", default_permissions=disabled
    )
    reminder_choices = [
        app_commands.Choice(name=label, value=key)
        for key, label in REMINDER_TYPES.items()
        if key != "task_deadline"
    ]

    async def show(interaction: discord.Interaction):
        await privileged(bot, interaction)
        await send_month(bot, interaction)

    async def event_list(interaction: discord.Interaction, поиск: str | None = None):
        await privileged(bot, interaction)
        await send_event_list(bot, interaction, поиск or "")

    @group.command(name="показать", description="Карточка или список групп")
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

    @group.command(name="переименовать", description="Переименовать группу")
    async def rename_group(interaction: discord.Interaction, группа: str, название: str):
        await privileged(bot, interaction)
        entry = await bot.planner.group(группа)
        name = await bot.planner.rename_group(entry["id"], название, actor=interaction.user.id)
        await saved(interaction, f"Группа переименована в **{escaped(name)}**.")

    @group.command(name="удалить", description="Удалить только группу")
    async def delete_group(interaction: discord.Interaction, группа: str, подтвердить: bool):
        await privileged(bot, interaction)
        confirmation_required(подтвердить)
        entry = await bot.planner.group(группа)
        await bot.planner.delete_group(entry["id"], actor=interaction.user.id)
        await saved(interaction, f"Группа **{escaped(entry['name'])}** удалена.")

    @group.command(name="перенести", description="Сменить группу события")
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

    async def personal_tasks(
        interaction: discord.Interaction, участник: discord.Member | None = None
    ):
        await privileged(bot, interaction)
        view = AssignedView(bot, interaction.user.id, участник.id if участник else None)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @task.command(name="открыть", description="Карточка задачи")
    async def open_task(interaction: discord.Interaction, задача: str):
        await privileged(bot, interaction)
        from .domain import task_code

        query = str(задача).strip()
        number = event_number(query)
        if number is None:
            rows = await bot.planner.assigned_tasks()
            matches = [
                r
                for r in rows
                if query
                and active_task(r)
                and query.casefold() in f"{task_code(r, r['side'])} {r['title']}".casefold()
            ]
            exact = [
                r
                for r in matches
                if query.casefold() in (r["title"].casefold(), task_code(r, r["side"]).casefold())
            ]
            matches = exact or matches
            if len(matches) > 1:
                choices = AssignedView(
                    bot, interaction.user.id, task_ids={r["id"] for r in matches}
                )
                await interaction.followup.send(
                    embed=await choices.render(), view=choices, ephemeral=True
                )
                return
            if not matches:
                raise UserError("Выбери задачу из подсказок по номеру, названию или коду.")
            number = matches[0]["id"]
        view = TaskSettings(bot, interaction.user.id, number)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @open_task.autocomplete("задача")
    async def suggest_task(interaction: discord.Interaction, current: str):
        from .domain import task_code

        if not organizer(bot, interaction):
            return []
        query = current.strip().casefold()
        number = event_number(query)
        if number is not None:
            row = await bot.planner.task(number)
            if row and active_task(row):
                return [
                    app_commands.Choice(
                        name=f"{task_code(row, row['side'])} · {row['title']}"[:100],
                        value=str(number),
                    )
                ]
        matches = []
        for row in await bot.planner.assigned_tasks():
            if not active_task(row):
                continue
            code = task_code(row, row["side"])
            if query in f"{code} {row['title']}".casefold() or event_number(query) == row["id"]:
                matches.append(
                    app_commands.Choice(name=f"{code} · {row['title']}"[:100], value=str(row["id"]))
                )
                if len(matches) == 25:
                    break
        return matches

    @event.command(name="добавить", description="Создать событие")
    @app_commands.describe(
        дата="Например 20.4",
        время="Например 19:00",
        описание="Текст анонса",
        дедлайн="Срок · 21.4 19:00",
        группа="Группа события",
        напомнить="20 мин, 2 дня. 0 — в момент старта",
    )
    async def add_event(
        interaction: discord.Interaction,
        название: str,
        группа: str,
        описание: str,
        дата: str | None = None,
        время: str | None = None,
        дедлайн: str | None = None,
        напомнить: str | None = None,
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
        group_entry = await bot.planner.group(группа)
        if group_entry["side"] != "MEM":
            raise UserError("Для группы ADM открой /с миты или /с проекты.")
        eid = await bot.planner.create_event(
            название,
            start,
            None,
            группа,
            interaction.user.id,
            interaction.user.id,
            description=описание or "",
            deadline=parse_deadline(дедлайн or "", tz),
            reminder_offsets=event_offsets(напомнить or ""),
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
        rows = await bot.planner.groups(
            side="MEM" if getattr(interaction, "command", None) is add_event else None
        )
        return [
            app_commands.Choice(name=f"#{row['id']} · {row['name']}"[:100], value=row["name"])
            for row in rows
            if key in group_key(row["name"]) or str(row["id"]) == current.strip().lstrip("#")
        ][:25]

    @event.command(name="анонсировать", description="Опубликовать в Discord")
    @app_commands.describe(
        начало="Например 20.4 19:00",
        канал="Голосовой канал",
        обложка="Файл PNG, JPEG, GIF или WebP до 8 МиБ",
        пост_канал="Канал анонса",
        пост_роль="Роль упоминания",
    )
    async def announce(
        interaction: discord.Interaction,
        событие: int,
        начало: str | None = None,
        канал: discord.VoiceChannel | discord.StageChannel | None = None,
        обложка: discord.Attachment | None = None,
        пост_канал: discord.TextChannel | None = None,
        пост_роль: discord.Role | None = None,
    ):
        await privileged(bot, interaction)
        recovered = await bot.roles.resolve_publication(событие)
        entry = await bot.planner.event(событие)
        if not entry:
            raise UserError("Событие не найдено или архивировано.")
        native_id = recovered or (entry["discord_id"] if entry["state"] != "canceled" else None)
        if native_id:
            post = await bot.db.one(
                "SELECT channel_id FROM event_announcements WHERE native_id=?", (native_id,)
            )
            link = discord_event_url(interaction.guild_id, native_id)
            text = f"Событие #{событие} уже опубликовано. {link}"
            if post:
                state = await bot.notifier.post_announcement(native_id)
                if state == "sent":
                    text += f"\nПост отправлен в <#{post['channel_id']}>."
                elif state in ("sending", "pending"):
                    text += f"\nПост в очереди для <#{post['channel_id']}>."
                else:
                    text += f"\nПроверьте доставку поста в <#{post['channel_id']}>."
            await saved(interaction, text)
            return
        voice_id = канал.id if канал else getattr(bot.config, "voice_channel_id", None)
        requested = parse_event_datetime(начало, bot.config.timezone) if начало else entry["starts"]
        scheduled = entry | {
            "starts": requested,
            "ends": requested + 1 if requested else None,
            "open_end": 1,
        }
        bot.roles.publication_options(scheduled, None, voice_id)
        post = await post_preferences(
            bot.db,
            channel_id=пост_канал.id if пост_канал else None,
            role_id=пост_роль.id if пост_роль else None,
        )
        if post[0] is None:
            raise UserError("Выбери текстовый канал для поста в поле пост_канал.")
        await publication_destination(bot, interaction.guild, *post, actor=interaction.user)
        view = PublishConfirmation(
            bot,
            interaction.user.id,
            entry,
            voice_id=voice_id,
            location=None,
            scheduled_start=requested,
            cover=обложка,
            post=post,
        )
        await interaction.followup.send(embed=view.render(), view=view, ephemeral=True)

    @event.command(name="настройки_поста", description="Канал и роль анонса")
    async def announcement_settings(
        interaction: discord.Interaction,
        канал: discord.TextChannel | None = None,
        роль: discord.Role | None = None,
    ):
        require_setup(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        channel_id, role_id = await post_preferences(
            bot.db, channel_id=канал.id if канал else None, role_id=роль.id if роль else None
        )
        if channel_id is None:
            raise UserError("Выбери канал для поста здесь или при первом анонсе.")
        if канал or роль:
            await publication_destination(
                bot, interaction.guild, channel_id, role_id, actor=interaction.user
            )
            await bot.db.write(
                "INSERT INTO announcement_defaults(id,channel_id,role_id) VALUES(1,?,?) "
                "ON CONFLICT(id) DO UPDATE SET channel_id=excluded.channel_id,"
                "role_id=excluded.role_id",
                (channel_id, role_id),
            )
        mention = f"с упоминанием <@&{role_id}>" if role_id else "без упоминания"
        await saved(interaction, f"Пост-анонс в <#{channel_id}> {mention}.")

    async def require_mem_event(eid):
        row = await bot.planner.event(eid)
        if not row or row["side"] != "MEM" or row.get("mem_meeting"):
            raise UserError("Нужно событие MEM. Для мита или проекта открой его карточку.")

    @event.command(name="удалить", description="В архив до публикации")
    async def delete_event(interaction: discord.Interaction, событие: int, подтвердить: bool):
        await privileged(bot, interaction)
        confirmation_required(подтвердить)
        await require_mem_event(событие)
        await bot.planner.archive_event(событие, interaction.user.id, unpublished_only=True)
        await saved(interaction, f"Событие #{событие} в архиве.")

    @event.command(name="отменить", description="Отменить событие")
    async def cancel_event(interaction: discord.Interaction, событие: int, подтвердить: bool):
        await privileged(bot, interaction)
        confirmation_required(подтвердить)
        await require_mem_event(событие)
        await bot.roles.cancel_event(событие, interaction.user.id)
        await saved(interaction, "Событие отменено.")

    @event.command(name="открыть", description="Карточка события")
    @app_commands.describe(событие="Название или номер события")
    async def open_event(interaction: discord.Interaction, событие: str | None = None):
        await privileged(bot, interaction)
        query = (событие or "").strip()
        if not query:
            await send_event_list(bot, interaction)
            return
        event_id = event_number(query)
        entry = await bot.planner.event(event_id) if event_id is not None else None
        if entry and entry["side"] == "MEM" and not entry.get("mem_meeting"):
            await send_tasks(bot, interaction, event_id)
            return
        matches = await matching_events(bot, query, kind="event")
        exact = [row for row in matches if row["title"].casefold() == query.casefold()]
        if len(exact or matches) == 1:
            await send_tasks(bot, interaction, (exact or matches)[0]["id"])
        else:
            await send_event_list(bot, interaction, query)

    def entry_suggestions(kind):
        async def suggest(interaction: discord.Interaction, current: str):
            if not organizer(bot, interaction):
                return []
            rows = await matching_events(bot, current, kind=kind)
            from .domain import task_code

            return [
                app_commands.Choice(
                    name=f"{task_code(r, r['side'])} · {r['title']}"[:100], value=f"#{r['id']}"
                )
                for r in rows[:25]
            ]

        return suggest

    open_event.autocomplete("событие")(entry_suggestions("event"))

    @task.command(name="добавить", description="Создать задачу")
    @app_commands.rename(событие="родительская_карточка")
    @app_commands.describe(
        событие="Номер проекта, мита или события",
        родитель="Номер родителя",
        зависит_от="Блокирующая задача",
        описание="Описание задачи",
        дедлайн="Дата и время, например 20.4 19:00",
    )
    async def add_task(
        interaction: discord.Interaction,
        событие: int,
        название: str,
        ответственный: discord.Member | discord.Role | None = None,
        родитель: int | None = None,
        зависит_от: int | None = None,
        описание: str | None = None,
        дедлайн: str | None = None,
    ):
        await privileged(bot, interaction)
        from .ui import selection

        people, roles = selection(interaction, [ответственный or interaction.user])
        tid = await bot.planner.add_task(
            событие,
            название,
            people,
            родитель,
            зависит_от,
            interaction.user.id,
            roles=roles,
            notified_roles=[m.id for m in ответственный.members if not m.bot] if roles else (),
            description=описание or "",
            deadline=parse_deadline(дедлайн or "", bot.config.timezone),
        )
        card = TaskSettings(bot, interaction.user.id, tid)
        await interaction.followup.send(embed=await card.render(), view=card, ephemeral=True)

    @task.command(name="удалить", description="В архив с подзадачами")
    async def delete_task(interaction: discord.Interaction, задача: int, подтвердить: bool):
        await privileged(bot, interaction)
        confirmation_required(подтвердить)
        await bot.planner.remove_task(задача, interaction.user.id)
        await saved(interaction, f"Задача #{задача} в архиве.")

    @remind.command(name="настроить", description="Настроить доставку")
    @app_commands.choices(тип=reminder_choices)
    async def configure_reminders(interaction: discord.Interaction, тип: str):
        require_setup(bot, interaction)
        settings = await bot.notifier.settings(тип)
        await interaction.response.send_modal(
            ReminderSettingsModal(bot, interaction.user.id, тип, settings)
        )

    @remind.command(name="отключить", description="Отключить выбранный тип")
    @app_commands.choices(тип=[choice for choice in reminder_choices if choice.value != "discord"])
    async def disable_reminders(interaction: discord.Interaction, тип: str):
        require_setup(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        await bot.notifier.disable(тип, actor=interaction.user.id)
        await saved(interaction, "Напоминания этого типа отключены.")

    @remind.command(name="показать", description="Правила доставки")
    async def show_reminders(interaction: discord.Interaction):
        await privileged(bot, interaction)
        embed = discord.Embed(title="Напоминания", color=0xA878FF)
        for kind, label in REMINDER_TYPES.items():
            if kind == "task_deadline":
                embed.add_field(
                    name=label, value="Настраиваются в карточке задачи или группы.", inline=False
                )
                continue
            settings = await bot.notifier.settings(kind)
            if not settings["offsets"]:
                embed.add_field(name=label, value="Выключены", inline=False)
                continue
            intervals = format_offsets(settings["offsets"])
            channel = f"<#{settings['channel_id']}>" if settings["channel_id"] else "канал поста"
            role_id = settings["role_id"] or (
                bot.config.event_role_id if kind == "discord" else None
            )
            mode = "канал и ЛС" if settings["send_dm"] else "только канал"
            mentions = [f"<@&{role_id}>"] if role_id else []
            if settings["user_id"]:
                mentions.append(f"<@{settings['user_id']}>")
            embed.add_field(
                name=label,
                value=(
                    f"{intervals} · {channel} · {mode}\n"
                    f"Упоминания · {', '.join(mentions) or 'пусто'}"
                ),
                inline=False,
            )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @service.command(name="статус", description="Права и сверка подписок")
    async def status(interaction: discord.Interaction):
        require_setup(bot, interaction)
        await interaction.response.defer(ephemeral=True)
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
            else "владелец сервера может подключить через /с сервис сообщество"
        )
        voice_issue = getattr(bot.community, "voice_access_issue", "")[:350]
        await interaction.followup.send(
            f"{issue}\nПоследняя успешная сверка: {last}\n"
            f"Ошибка: {escaped(bot.roles.last_error or 'нет')[:650]}\n"
            f"Голосовые каналы · {voice_issue or 'без ошибок'}\n"
            f"Посты в очереди · {pending['total']}. Без подтверждения · {unconfirmed['total']}\n"
            f"Старых общих плашек: {len(await bot.db.rows('SELECT message_id FROM panels'))}\n"
            f"Сообщество · {setup}\n"
            f"Сообщения сообщества в очереди · {delivery['queued']}, "
            f"без подтверждения · {delivery['uncertain']}",
            ephemeral=True,
        )

    @service.command(name="сверить", description="Сверить роли по подпискам")
    @app_commands.checks.cooldown(1, 60, key=lambda i: i.guild_id)
    async def reconcile(interaction: discord.Interaction):
        require_setup(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        success = await bot.roles.reconcile()
        await interaction.followup.send(
            "Сверка завершена."
            if success
            else "Сверка отложена или не удалась. Подробности: /с сервис статус.",
            ephemeral=True,
        )

    async def help_command(interaction: discord.Interaction):
        require_home(bot, interaction)
        view = MemberHelpView(bot, interaction.user.id)
        await interaction.response.send_message(
            embed=await view.render(member=interaction.user), view=view, ephemeral=True
        )

    @bot.tree.command(name="гайд", description="Быстрые переходы к панелям участника")
    async def guide(interaction: discord.Interaction):
        from .dashboard import MemberGuide

        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await MemberGuide(bot, interaction.user.id).open(interaction)

    for name in ("помощь", "help"):
        bot.tree.command(name=name, description="Справка участника")(help_command)

    org = app_commands.Group(
        name="с", description="Работа организатора", default_permissions=disabled
    )
    for command_group in (event, task, service, group, remind):
        org.add_command(command_group)

    catalog_events = org.command(name="события", description="Список событий")(event_list)
    catalog_events.autocomplete("поиск")(entry_suggestions("event"))
    org.command(name="группы", description="Группы событий")(show_group.callback)
    org.command(name="задачи", description="Список задач")(personal_tasks)

    @org.command(name="миты", description="Миты ADM и MEM")
    async def meets(interaction: discord.Interaction, поиск: str | None = None):
        await privileged(bot, interaction)
        await send_event_list(bot, interaction, поиск or "", kind="meet")

    meets.autocomplete("поиск")(entry_suggestions("meet"))

    @org.command(name="проекты", description="Проекты ADM")
    @app_commands.describe(проект="Номер, полный код или название проекта")
    async def projects(interaction: discord.Interaction, проект: str | None = None):
        await privileged(bot, interaction)
        await send_event_list(bot, interaction, проект or "", kind="project")

    projects.autocomplete("проект")(entry_suggestions("project"))

    org.command(name="календарь", description="Календарь")(show)

    @org.command(name="очередь", description="Доставка сообщений")
    async def delivery_queue(interaction: discord.Interaction):
        from .queue_ui import DeliveryQueue

        await privileged(bot, interaction)
        view = DeliveryQueue(bot, interaction.user.id)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @org.command(name="помощь", description="Справка Julian")
    async def org_help(interaction: discord.Interaction):
        require_organizer(bot, interaction)
        view = HelpView(bot, interaction.user.id)
        await interaction.response.send_message(
            embed=view.render(interaction), view=view, ephemeral=True
        )

    @bot.tree.command(name="я", description="Мои задачи, события и дедлайны")
    async def mine(interaction: discord.Interaction):
        require_home(bot, interaction)
        await open_mine(interaction, admin=organizer(bot, interaction))

    @org.command(name="я", description="Мои задачи и события")
    async def admin_mine(interaction: discord.Interaction):
        require_organizer(bot, interaction)
        await open_mine(interaction, admin=True)

    async def open_mine(interaction, *, admin):
        from .dashboard import MemberCabinet
        from .workspace import MyWorkspace

        await interaction.response.defer(ephemeral=True)
        view = MyWorkspace(
            bot,
            interaction.user.id,
            admin=admin,
            return_to=None if admin else MemberCabinet(bot, interaction.user.id),
        )
        from .live_tasks import track_panel

        message = await interaction.followup.send(
            embed=await view.render(), view=view, ephemeral=True
        )
        track_panel(view, message)

    @org.command(name="панель", description="Панель организатора")
    async def organizer_panel(interaction: discord.Interaction):
        from .dashboard import OrganizerDashboard

        await privileged(bot, interaction)
        view = OrganizerDashboard(bot, interaction.user.id)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    install_setup(bot, org)
    install_delivery(bot, org)
    from .players import install_player_panel

    install_community_commands(bot, org, event, service)
    install_player_panel(bot, org)
    from .manage import install_management

    install_management(bot, service)
    from .role_admin import install_roles

    install_roles(bot, org)
    from .role_guard import install_guard

    guard_commands = install_guard(bot, service)

    async def check_org(interaction):
        if not organizer(bot, interaction):
            raise app_commands.CheckFailure("Нужна роль организатора.")
        return True

    async def check_player(interaction):
        from .moderation import can_manage

        if organizer(bot, interaction) or await can_manage(bot, interaction):
            return True
        raise app_commands.CheckFailure("Нужна роль организатора или модерации.")

    async def check_setup(interaction):
        try:
            require_setup(bot, interaction)
        except UserError as exc:
            raise app_commands.CheckFailure(str(exc)) from exc
        return True

    for command in org.walk_commands():
        if isinstance(command, app_commands.Command) and command not in guard_commands:
            command.checks.insert(
                0,
                {"джул": check_setup, "плохие_дети": check_player}.get(
                    command.name,
                    check_setup
                    if command.parent is service
                    or command.name == "настройки_поста"
                    or command.parent is remind
                    and command.name in ("настроить", "отключить")
                    else check_org,
                ),
            )
    bot.tree.add_command(org)
    from .command_hints import describe_options
    from .faction_ui import install_factions

    install_factions(bot)
    describe_options(bot.tree)

    @bot.tree.error
    async def on_error(interaction, error):
        error = getattr(error, "original", error)
        if isinstance(error, app_commands.CommandOnCooldown):
            error = UserError(f"Подожди {error.retry_after:.0f} секунд перед повторной сверкой.")
        elif isinstance(error, app_commands.CheckFailure):
            error = UserError(str(error))
        await error_reply(interaction, error)


class AssignedView(ResultsView):
    section = "task"

    def __init__(self, bot, user_id, owner_id=None, *, return_to=None, task_ids=None):
        super().__init__(bot, user_id)
        self.task_ids = task_ids
        self.assignee_filter = owner_id
        self.assignee_role = False
        self.state_filter = self.group_filter = None
        self.sort = "due"
        self.return_to = return_to

    async def render(self):
        import json

        from .domain import member_roles, role_ids, task_code, task_filter_stage
        from .workspace import add_closed_toggle, filter_rows, open_filters

        user = self.assignee_filter if not self.assignee_role else None
        roles = await member_roles(self.bot, user) if user else ()
        rows = await self.bot.planner.assigned_tasks(user, roles=roles)
        if self.task_ids is not None:
            rows = [r for r in rows if r["id"] in self.task_ids]
        if self.assignee_role:
            rows = [r for r in rows if self.assignee_filter in role_ids(r)]
        for row in rows:
            row["group_ids"] = json.loads(row["groups"])
            row["display_state"] = task_filter_stage(row)
        rows = filter_rows(rows, self)
        total = max(1, (len(rows) + 7) // 8)
        self.page = max(0, min(self.page, total - 1))
        shown = rows[self.page * 8 : (self.page + 1) * 8]
        tz = self.bot.config.timezone
        embed = discord.Embed(
            title="Задачи",
            description=(
                f"<@{'&' if self.assignee_role else ''}{self.assignee_filter}>"
                if self.assignee_filter
                else "Все ответственные"
            ),
            color=0xA878FF,
        )
        for task in shown:
            deadline = stamp(task["deadline"], tz) if task["deadline"] is not None else "не задан"
            assigner = (
                f"<@{task['assigned_by']}>" if task["assigned_by"] is not None else "Нет записи"
            )
            embed.add_field(
                name=f"{task_code(task, task['side'])} · {escaped(task['title'])}"[:256],
                value=(
                    f"{TASK_STATE_LABELS[task_stage(task)]} · "
                    f"{escaped(task['event_title'])} · дедлайн {deadline}\n"
                    + (
                        f"Кто назначил · {assigner}"
                        if user
                        else f"Ответственные · {display_people(task, limit=5)}"
                    )
                ),
                inline=False,
            )
        if not shown:
            embed.description += "\nПо выбранным условиям задач нет."
        embed.set_footer(text=f"{self.page + 1}/{total} · задач {len(rows)}")
        self.clear_items()
        if shown:
            options = [
                discord.SelectOption(
                    label=task_code(t) if t["side"] == "ADM" else t["title"][:100],
                    value=str(t["id"]),
                    description=f"{t['title']} · {t['event_title']}"[:100],
                )
                for t in rows
            ]
            picker = SearchableSelect(
                placeholder="Открыть задачу",
                row=0,
                options=options[self.page * 8 : (self.page + 1) * 8],
                search_options=options,
            )

            async def choose(interaction, value):
                await interaction.response.defer(ephemeral=True, thinking=True)
                view = TaskSettings(self.bot, interaction.user.id, int(value))
                await interaction.followup.send(
                    embed=await view.render(), view=view, ephemeral=True
                )

            picker.navigate(choose)
            self.add_item(picker)
        filters = discord.ui.Button(label="Фильтры", row=2)

        async def change_filters(i):
            require_organizer(self.bot, i, user_id=self.user_id)
            await open_filters(i, self)

        filters.callback = change_filters
        self.add_item(filters)
        add_closed_toggle(self, row=2)
        if self.return_to is not None:
            add_back_button(self, self.return_to, label="К панели", row=1)
        self.page_controls(total)
        return embed
