import calendar
import json
import logging
from datetime import date, datetime, time, timedelta

import discord

from .access import organizer, staff_channel
from .bot_feedback import interaction_text
from .domain import (
    ENTRY_GENITIVE,
    ENTRY_NAMES,
    EVENT_DESCRIPTION_LIMIT,
    EVENT_STATES,
    EVENT_TITLE_LIMIT,
    MAX_SELECTED_MEMBERS,
    TASK_DESCRIPTION_LIMIT,
    TASK_STATE_LABELS,
    TASK_STATES,
    UserError,
    assignee_ids,
    audience_ids,
    date_range,
    entry_kind,
    event_stage,
    parse_time,
    role_ids,
    task_code,
    task_stage,
)
from .notifications import (
    EVENT_REMINDERS,
    REMINDER_OFFSETS,
    REMINDER_TYPES,
    TEXT_CHANNEL_TYPES,
    delivery_select,
    destination,
    discord_event_url,
    event_destination,
    event_offsets,
    publication_destination,
)
from .reminder_intervals import EXAMPLE, reminder_timing
from .select_search import SearchableModal, SearchableSelect

log = logging.getLogger(__name__)
PAGE_SIZE = 8
TASK_PAGE_SIZE = 6
EVENT_COVER_LIMIT = 8 * 1024 * 1024


def escaped(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(text)))


def user_tags(user_ids):
    return " ".join(f"<@{user_id}>" for user_id in user_ids)


def display_people(row, limit=None):
    ids = assignee_ids(row)
    tags = [f"<@{uid}>" for uid in ids] + [f"<@&{rid}>" for rid in role_ids(row)]
    shown = " ".join(tags[:limit])
    if limit is not None and len(tags) > limit:
        shown += f" +{len(tags) - limit}"
    return shown or "Пока никто"


def assignment_line(task, *, detailed=False):
    by_assigner = {}
    for user_id, assigner in json.loads(task["assignments"]).items():
        by_assigner.setdefault(assigner, []).append(user_id)
    if not by_assigner:
        return ""
    if detailed and len(by_assigner) > 1:
        lines = [
            f"{user_tags([assigner]) if assigner is not None else 'Нет записи'}"
            f" → {user_tags(people)}"
            for assigner, people in by_assigner.items()
        ]
        return "\n**Кто назначил → кому**\n" + "\n".join(lines)
    assigners = sorted(person for person in by_assigner if person is not None)
    shown = user_tags(assigners[:3]) or "Нет записи"
    if len(assigners) > 3:
        shown += f" +{len(assigners) - 3}"
    return f"\n**Кто назначил** · {shown}"


def selected_people(interaction, values):
    people = set()
    for value in values:
        user_id = int(getattr(value, "id", value))
        member = (
            value if isinstance(value, discord.Member) else interaction.guild.get_member(user_id)
        )
        if member is None or member.bot:
            raise UserError("Выбери людей с этого сервера. Боты тут за компанию.")
        people.add(user_id)
    return sorted(people)


def selection(interaction, values):
    roles = [v for v in values if isinstance(v, discord.Role)]
    if any(v.id == interaction.guild.id or v.guild.id != interaction.guild.id for v in roles):
        raise UserError("Выбери роли этого сервера, кроме @everyone.")
    return selected_people(interaction, [v for v in values if v not in roles]), sorted(
        v.id for v in roles
    )


def assignment_select(row):
    defaults = default_users(assignee_ids(row)) if row else []
    defaults += [
        discord.SelectDefaultValue(id=rid, type=discord.SelectDefaultValueType.role)
        for rid in role_ids(row or {})
    ]
    return discord.ui.MentionableSelect(
        placeholder="Люди и роли",
        min_values=0,
        max_values=MAX_SELECTED_MEMBERS,
        required=False,
        default_values=defaults,
    )


def default_users(user_ids):
    return [
        discord.SelectDefaultValue(id=user_id, type=discord.SelectDefaultValueType.user)
        for user_id in user_ids
    ]


def selected_channel(select):
    if not select.values:
        return None
    value = select.values[0]
    return int(getattr(value, "id", value))


def require_organizer(bot, interaction, *, user_id=None):
    if not organizer(bot, interaction):
        raise UserError("Тут вход по роли организатора.")
    if user_id is not None and interaction.user.id != user_id:
        raise UserError("Это чужая форма. Открой свою.")


def acknowledgement_lost(error):
    return isinstance(error, discord.InteractionResponded) or (
        isinstance(error, discord.HTTPException) and error.code in (40060, 10062)
    )


async def consume_confirmation(view, interaction, *, replay_ok=False):
    """Claim the entire preview before acknowledging a click or making changes."""
    if view.is_finished() or getattr(view, "_confirmation_id", None) is not None:
        if replay_ok and getattr(view, "_confirmation_id", None) == interaction.id:
            return False
        raise UserError("Это подтверждение уже закрыто.")
    view._confirmation_id = interaction.id if replay_ok else True
    try:
        await interaction.response.defer()
        await interaction.edit_original_response(view=None)
    except (discord.HTTPException, discord.InteractionResponded) as exc:
        # No mutation has run. A new click may try again while the preview is visible.
        view._confirmation_id = None
        if acknowledgement_lost(exc):
            return False
        raise
    view.stop()
    return True


async def clear_dm_actions(interaction):
    if interaction.message is not None:
        try:
            await interaction.message.edit(view=None)
        except (discord.NotFound, discord.Forbidden):
            pass
        except discord.HTTPException:
            log.warning("Could not clear closed DM actions", exc_info=True)


async def error_reply(interaction, error):
    if acknowledgement_lost(error):
        return
    if isinstance(error, UserError):
        message = str(error)
    else:
        log.error("Discord interaction failed", exc_info=(type(error), error, error.__traceback__))
        message = "Действие не завершено. Подробности в журнале бота."
    try:
        message = interaction_text(interaction, message)
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except (discord.HTTPException, discord.InteractionResponded) as exc:
        if not acknowledgement_lost(exc):
            raise


def short(value):
    return f"{value.day}.{value.month}"


def stamp(value, tz):
    local = datetime.fromtimestamp(value, tz)
    return f"{short(local)} {local:%H:%M}"


def local_date(value, tz):
    try:
        day, month = map(int, value.strip().split("."))
        return datetime.now(tz).date().replace(day=day, month=month)
    except ValueError:
        raise UserError("Дата в формате Д.М, например 20.4.") from None


def datetime_input(value, tz):
    local = datetime.fromtimestamp(value, tz)
    if (
        local.year == datetime.now(tz).year
        and local.utcoffset() == local.replace(fold=1 - local.fold).utcoffset()
    ):
        return stamp(value, tz)
    return local.isoformat(sep=" ", timespec="minutes")


def parse_event_datetime(value, tz, *, end=False, default_day=None):
    value = value.strip()
    if value in ("", "-"):
        return None
    if default_day and ":" in value and not any(char in value for char in ". T"):
        value = f"{default_day} {value}"
    day, _, clock = value.partition(" ")
    if "." in day and "-" not in day:
        value = f"{local_date(day, tz)} {clock.strip()}".strip()
    return parse_time(value, tz, end_of_day=end)


def parse_deadline(value, tz):
    value = value.strip()
    if value in ("", "-"):
        return None
    day_text, *clock = value.split(maxsplit=1)
    try:
        day = date.fromisoformat(day_text) if "-" in day_text else local_date(day_text, tz)
        at = time.fromisoformat(clock[0]) if clock else time(23, 59)
    except (ValueError, UserError):
        raise UserError("Дедлайн пиши как 20.4 19:00 или 2026-04-20 19:00.") from None
    return parse_time(datetime.combine(day, at).isoformat(), tz)


def interval(row, tz):
    if row["starts"] is None:
        return "Без расписания"
    start = stamp(row["starts"], tz)
    if row.get("open_end"):
        return start
    return start + " → " + stamp(row["ends"], tz)


def display_groups(row, limit=100):
    groups = ", ".join(escaped(name) for name in json.loads(row["group_names"]))
    return (groups[: limit - 1] + "…" if len(groups) > limit else groups) or "Без группы"


def calendar_embed(rows, tz, *, private, page=0, starts=None, ends=None):
    total = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), total - 1)
    selected = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    lines = []
    for row in selected:
        dates = interval(row, tz)
        if private:
            owner = display_people(row, limit=2)
            if row.get("deadline") is not None:
                dates += f" · срок до {stamp(row['deadline'], tz)}"
            kind = (
                "Проект "
                if row.get("project")
                else "Мит "
                if row.get("side") == "ADM" or row.get("mem_meeting")
                else ""
            )
            lines.append(
                f"**{kind}{task_code(row, row['side'])} · {escaped(row['title'])[:185]}**\n"
                f"{dates}\n{display_groups(row, 85)} · {EVENT_STATES[row['state']]}"
                f" · {owner}"
            )
        else:
            # Deliberately never interpolate title, group, owner, Discord URL or IDs here.
            lines.append(f"**Событие**\n{dates}")
    embed = discord.Embed(
        title="Календарь организатора" if private else "Календарь событий",
        description="\n\n".join(lines) or "Тут пока тихо. Событий нет.",
        color=0xA878FF if private else 0x4DB6AC,
    )
    embed.set_footer(text=f"{tz.key} · {page + 1}/{total} · всего {len(rows)}")
    return embed, page, total


class SafeView(discord.ui.View):
    def __init__(self, bot, user_id, *, private=True):
        super().__init__(timeout=600)
        self.bot = bot
        self.user_id = user_id
        self.private = private

    async def interaction_check(self, interaction):
        try:
            if (
                interaction.guild_id != self.bot.config.guild_id
                or interaction.user.id != self.user_id
            ):
                raise UserError("Это чужая карточка. Открой свою через команду.")
            if self.private:
                require_organizer(self.bot, interaction)
            return True
        except UserError as exc:
            await error_reply(interaction, exc)
            return False

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)


class CalendarView(SafeView):
    def __init__(self, bot, user_id, starts, ends, private, group=None):
        super().__init__(bot, user_id, private=private)
        self.starts, self.ends, self.group = starts, ends, group
        self.page = 0
        self.rows = []
        self.selected = None

    async def render(self):
        self.rows = await self.bot.planner.list_events(
            self.starts, self.ends, private=self.private, group=self.group, completed=False
        )
        embed, self.page, total = calendar_embed(
            self.rows,
            self.bot.config.timezone,
            private=self.private,
            page=self.page,
            starts=self.starts,
            ends=self.ends,
        )
        self.clear_items()
        selected = self.rows[self.page * PAGE_SIZE : (self.page + 1) * PAGE_SIZE]
        if self.private and selected:
            options = [
                discord.SelectOption(label=f"#{r['id']} {r['title']}"[:100], value=str(r["id"]))
                for r in self.rows
            ]
            start = self.page * PAGE_SIZE
            select = SearchableSelect(
                placeholder="Открыть карточку",
                row=0,
                options=options[start : start + PAGE_SIZE],
                search_options=options,
            )

            async def choose(interaction, value):
                await interaction.response.defer(ephemeral=True)
                await send_tasks(self.bot, interaction, int(value))

            select.navigate(choose)
            self.add_item(select)
        for label, delta in [("←", -1), ("Обновить", 0), ("→", 1)]:
            button = discord.ui.Button(
                label=label,
                row=1,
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


async def send_calendar(bot, interaction, starts=None, ends=None, group=None):
    if starts is None or ends is None:
        starts, ends = date_range(None, None, bot.config.timezone)
    private = organizer(bot, interaction)
    view = CalendarView(bot, interaction.user.id, starts, ends, private, group)
    await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)


def ordered_tasks(rows, expanded):
    children = {}
    for row in rows:
        children.setdefault(row["parent_id"], []).append(row)
    result = []

    def visit(parent, depth):
        for row in children.get(parent, []):
            result.append((row, depth))
            if row["id"] in expanded:
                visit(row["id"], depth + 1)

    visit(None, 0)
    return result


async def replace_view(interaction, view):
    from .live_tasks import track_panel

    await interaction.response.defer()
    message = await interaction.edit_original_response(embed=await view.render(), view=view)
    track_panel(view, message)


def add_back_button(view, target, *, label, row, close=False):
    button = discord.ui.Button(label=label, row=row)

    async def go_back(interaction):
        if isinstance(target, SafeView) and target.private:
            require_organizer(target.bot, interaction, user_id=target.user_id)
        if close:
            if await consume_confirmation(view, interaction):
                await interaction.edit_original_response(embed=await target.render(), view=target)
        else:
            await replace_view(interaction, target)

    button.callback = go_back
    view.add_item(button)


async def refresh_card(card, interaction, reply, *, focus_task_id=None):
    try:
        if focus_task_id is None:
            embed = await card.render()
        else:
            embed = await card.render(focus_task_id=focus_task_id)
        if interaction.message is None:
            await interaction.followup.send(reply, embed=embed, view=card, ephemeral=True)
            return
        await interaction.edit_original_response(embed=embed, view=card)
    except (discord.HTTPException, UserError):
        log.warning("Could not refresh card %s", type(card).__name__, exc_info=True)
        reply += "\nКарточка не обновилась. Открой событие заново."
    await interaction.followup.send(reply, ephemeral=True)


class TaskFieldsModal(discord.ui.Modal):
    def __init__(self, card, *, parent=None, task=None):
        if task is not None:
            heading = f"Поля задачи #{task['id']}"
        else:
            heading = "Новая подзадача" if parent is not None else "Новая задача"
        super().__init__(title=heading, timeout=600)
        self.card = card
        self.parent_task_id = parent
        self.task = task
        saved = task or {}
        self.initial_due = (
            datetime_input(saved["deadline"], card.bot.config.timezone)
            if saved.get("deadline") is not None
            else ""
        )
        self.task_title = discord.ui.TextInput(
            max_length=160, default=saved.get("title"), placeholder="Например, подготовить повестку"
        )
        self.description = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=TASK_DESCRIPTION_LIMIT,
            default=saved.get("description") or None,
            placeholder="Контекст, ссылки, что должно получиться",
        )
        self.assignee = assignment_select(task)
        self.due = discord.ui.TextInput(
            placeholder="20.4 19:00",
            required=False,
            max_length=32,
            default=self.initial_due or None,
        )
        self.add_item(discord.ui.Label(text="Название задачи", component=self.task_title))
        self.add_item(discord.ui.Label(text="Описание", component=self.description))
        self.add_item(
            discord.ui.Label(
                text="Ответственные",
                component=self.assignee,
                description=(
                    "Пустой список снимет назначения."
                    if task is not None
                    else "Оставишь пустым — запишу задачу на тебя."
                ),
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Дедлайн · дата и время",
                component=self.due,
                description="Дата без времени означает 23:59. Пустое поле снимет срок.",
            )
        )
        if task is None:
            self.ping_channel = discord.ui.ChannelSelect(
                placeholder="Без сообщения в канал",
                channel_types=list(TEXT_CHANNEL_TYPES),
                min_values=0,
                required=False,
            )
            self.add_item(
                discord.ui.Label(
                    text="Канал уведомления",
                    component=self.ping_channel,
                    description="В этот канал придёт сообщение о назначении. Можно пропустить.",
                )
            )

    async def on_submit(self, interaction):
        bot = self.card.bot
        require_organizer(bot, interaction, user_id=self.card.user_id)
        actor = interaction.user
        people, roles = selection(interaction, self.assignee.values)
        new_roles = set(roles) - set(role_ids(self.task or {}))
        notified = {
            m.id for r in self.assignee.values if r.id in new_roles for m in r.members if not m.bot
        }
        due = str(self.due).strip()
        await interaction.response.defer(ephemeral=True, thinking=interaction.message is None)
        if self.task is not None:
            changes = {}
            if str(self.task_title) != self.task["title"]:
                changes["title"] = str(self.task_title)
            if str(self.description) != self.task["description"]:
                changes["description"] = str(self.description)
            if due != self.initial_due:
                changes["deadline"] = parse_deadline(due, bot.config.timezone)
            if roles != role_ids(self.task):
                changes["roles"] = roles
                changes["notified_roles"] = notified
            if people != assignee_ids(self.task):
                changes["owner"] = people
            if changes:
                await bot.planner.change_task(self.task["id"], actor.id, **changes)
            await refresh_card(
                self.card, interaction, "Поля записал." if changes else "Без правок."
            )
            return

        deadline = parse_deadline(due, bot.config.timezone)
        channel_id = selected_channel(self.ping_channel)
        task_id = await bot.planner.add_task(
            self.card.event_id,
            str(self.task_title),
            people or ([] if roles else [actor.id]),
            self.parent_task_id,
            None,
            actor.id,
            deadline=deadline,
            description=str(self.description),
            roles=roles,
            notified_roles=notified,
        )
        reply = f"Задача #{task_id} создана."
        if channel_id is not None:
            try:
                channel = await ping_assignees(bot, interaction, task_id, channel_id)
            except UserError as exc:
                reply += f"\nНе удалось отправить уведомление. {exc}"
            else:
                reply += f" Сообщение отправлено в {channel.mention}."

        try:
            if interaction.message is not None:
                await interaction.edit_original_response(
                    embed=await self.card.render(focus_task_id=task_id), view=self.card
                )
        except (discord.HTTPException, UserError):
            log.warning("Could not refresh event after task creation", exc_info=True)
        task_card = TaskSettings(bot, actor.id, task_id, event_view=self.card)
        await interaction.followup.send(
            reply, embed=await task_card.render(), view=task_card, ephemeral=True
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class JournalEntryModal(discord.ui.Modal):
    def __init__(self, card, event_id, *, task_id, problem=True, current_problem=""):
        super().__init__(title="Где застряли?" if problem else "Заметка", timeout=600)
        self.card = card
        self.event_id = event_id
        self.task_id = task_id
        self.problem = problem
        self.text = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            max_length=800 if problem else 1500,
            placeholder="Что мешает продолжить?" if problem else "Что важно записать?",
            default=current_problem or None,
        )
        self.tags = discord.ui.UserSelect(
            placeholder="Можно выбрать нескольких",
            min_values=0,
            max_values=MAX_SELECTED_MEMBERS,
            required=False,
        )
        self.channel = discord.ui.ChannelSelect(
            placeholder="В карточке",
            channel_types=list(TEXT_CHANNEL_TYPES),
            min_values=0,
            required=False,
        )
        self.add_item(
            discord.ui.Label(
                text="Что мешает и чем помочь?" if problem else "Что записать?", component=self.text
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Кого тегнуть?",
                component=self.tags,
                description="Выберите канал, чтобы отправить уведомление.",
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Куда отправить?",
                component=self.channel,
                description="Запись увидят все, у кого есть доступ к выбранному каналу.",
            )
        )

    async def on_submit(self, interaction):
        card = self.card
        bot = card.bot
        require_organizer(bot, interaction, user_id=card.user_id)
        tags = selected_people(interaction, self.tags.values)
        channel_id = selected_channel(self.channel)
        await interaction.response.defer(ephemeral=True, thinking=interaction.message is None)
        event = await bot.planner.event(self.event_id)
        if not event:
            raise UserError("Событие уже в архиве.")
        task_line = ""
        task = await bot.planner.change_task(
            self.task_id,
            interaction.user.id,
            state="blocked",
            problem=str(self.text),
            tags=tags,
        )
        text = task["problem"]
        task_line = f"\nЗадача #{task['id']} · {escaped(task['title'])}"
        title = "⛔ Проблема"
        reply = "Пометил задачу как проблемную и записал причину в карточку."
        if channel_id is not None:
            notice = discord.Embed(
                title=title,
                description=f"**{escaped(event['title'])}**{task_line}\n\n{escaped(text)}",
                color=0xD95757 if self.problem else 0xA878FF,
            )
            notice.add_field(name="Записал", value=interaction.user.mention)
            try:
                target = await post_notice(
                    interaction,
                    channel_id,
                    tags,
                    notice,
                    side=event["side"],
                    organizer_role=bot.config.organizer_role_id,
                )
            except UserError as exc:
                reply += f"\nСообщение не долетело. {exc}"
            else:
                reply += f" Отправил в {target.mention}."
        elif tags:
            reply += " Теги оставил в карточке."
        focus = self.task_id if isinstance(card, TaskView) else None
        await refresh_card(card, interaction, reply, focus_task_id=focus)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class TaskView(SafeView):
    show_closed = False

    def __init__(self, bot, user_id, event_id, *, return_to=None, tasks_only=False):
        super().__init__(bot, user_id)
        self.tasks_only = tasks_only
        self.event_id = event_id
        self.return_to = return_to
        self.page = 0
        self.selected = None
        self.rows = []
        self.expanded = set()

    async def render(self, *, focus_task_id=None):
        event = await self.bot.planner.event(self.event_id)
        if not event:
            raise UserError("Событие архивировано.")
        if entry_kind(event) == "meet" and not self.tasks_only and focus_task_id is None:
            from .meetings import meeting_card

            return await meeting_card(self, event)
        if focus_task_id is not None:
            self.tasks_only = True
        from .domain import active_task
        from .workspace import add_closed_toggle

        tasks = await self.bot.planner.tasks(self.event_id)
        self.rows = tasks if self.show_closed else [r for r in tasks if active_task(r)]
        if focus_task_id is not None:
            parents = {row["id"]: row["parent_id"] for row in self.rows}
            parent = parents.get(focus_task_id)
            while parent is not None:
                self.expanded.add(parent)
                parent = parents[parent]
        ordered = ordered_tasks(self.rows, self.expanded)
        if focus_task_id is not None:
            for index, (row, _) in enumerate(ordered):
                if row["id"] == focus_task_id:
                    self.page = index // TASK_PAGE_SIZE
                    self.selected = focus_task_id
                    break
        total = max(1, (len(ordered) + TASK_PAGE_SIZE - 1) // TASK_PAGE_SIZE)
        self.page = min(max(self.page, 0), total - 1)
        page_rows = ordered[self.page * TASK_PAGE_SIZE : (self.page + 1) * TASK_PAGE_SIZE]
        if self.selected not in {r["id"] for r, _ in page_rows}:
            self.selected = page_rows[0][0]["id"] if page_rows else None
        embed = discord.Embed(
            title=f"Событие {task_code(event, event['side'])} · {event['title']}"[:256],
            color=0xA878FF,
        )
        closed_count = sum(not active_task(r) for r in tasks)
        done = sum(r["state"] == "done" and r.get("conclusion") != "canceled" for r in tasks)
        blocked = sum(bool(r["problem"]) for r in self.rows)
        tz = self.bot.config.timezone
        schedule = interval(event, tz)
        if event["deadline"] is not None:
            schedule += f"\nДедлайн · {stamp(event['deadline'], tz)}"
        embed.description = (
            f"**{event['side']} · {EVENT_STATES[event['state']]}** · {display_groups(event)}\n"
            f"{schedule}\n"
            f"Ведут событие · {display_people(event, limit=4)}\n"
            f"📋 Закрыто задач: {closed_count}/{len(tasks)} · Проблемы: {blocked}"
        )
        if entry_kind(event) != "event":
            heading = "Проект" if event["project"] else "Задачи мита"
            embed.title = f"{heading} {task_code(event, event['side'])} · {event['title']}"[:256]
            embed.description = (
                f"**{event['side']} · {display_groups(event)}** · выполнено {done}/{len(tasks)}"
            )
        parent_ids = {row["parent_id"] for row in self.rows if row["parent_id"] is not None}
        if not page_rows:
            if tasks:
                embed.add_field(name="Нет активных задач", value="Завершённые и отменённые скрыты.")
            else:
                embed.add_field(name="Пока нет задач", value="Нажми «➕ Задача».")
        for row, depth in page_rows:
            owner = display_people(row, limit=5)
            dependency = f" · зависит от #{row['depends_on']}" if row["depends_on"] else ""
            parent = f"↳ #{row['parent_id']} · " if depth else ""
            deadline = (
                " · до " + stamp(row["deadline"], self.bot.config.timezone)
                if row.get("deadline") is not None
                else ""
            )
            problem = "\n⛔ " + escaped(row["problem"]) if row["problem"] else ""
            branch = ""
            if row["id"] in parent_ids:
                branch = "▾ " if row["id"] in self.expanded else "▸ "
            stage = task_stage(row)
            status = TASK_STATE_LABELS[stage]
            indent = " " * depth
            project_title = f"{indent}{escaped(row['title'])}\n"
            embed.add_field(
                name=(f"{indent}{branch}{TASK_STATES[stage]} {task_code(row, event['side'])}"),
                value=(
                    f"{project_title}{indent}**{status}** · {parent}{owner}{deadline}{dependency}"
                    f"{assignment_line(row)}{problem}"
                )[:680],
                inline=False,
            )
        embed.set_footer(text=f"{self.page + 1}/{total} · кнопки для выбранной задачи")
        if event["description"]:
            heading = "\n\n**Описание**\n"
            room = min(500, 6000 - len(embed) - len(heading))
            if room > 1:
                description = escaped(event["description"])
                if len(description) > room:
                    description = description[: room - 1] + "…"
                embed.description += heading + description
        self.clear_items()
        if page_rows:
            search_options = [
                discord.SelectOption(
                    label=f"{task_code(r)} · {r['title']}"[:100]
                    if event["side"] == "ADM"
                    else f"#{r['id']} · {r['title']}"[:100],
                    description=r["title"][:100],
                    value=str(r["id"]),
                )
                for r in self.rows
            ]
            select = SearchableSelect(
                placeholder="Выбери задачу",
                search_options=search_options,
                row=0,
                options=[
                    discord.SelectOption(
                        label=(
                            f"{task_code(r)}"
                            if event["side"] == "ADM"
                            else f"{'↳ ' * depth}#{r['id']} {r['title']}"
                        )[:100],
                        value=str(r["id"]),
                        description=TASK_STATE_LABELS[task_stage(r)],
                        default=r["id"] == self.selected,
                    )
                    for r, depth in page_rows
                ],
            )

            async def choose(interaction, value):
                self.selected = int(value)
                embed = await self.render(focus_task_id=self.selected if select.query else None)
                await interaction.response.edit_message(embed=embed, view=self)

            select.navigate(choose)
            self.add_item(select)
        chosen = next((r for r, _ in page_rows if r["id"] == self.selected), None)
        if chosen:
            add_task_stage(self, chosen, row=1)

        for label, make_child in [("Задача", False), ("Подзадача", True)]:
            button = discord.ui.Button(
                label=label, emoji="➕", row=2, disabled=make_child and self.selected is None
            )

            async def add(interaction, child=make_child):
                parent = self.selected if child else None
                if child and parent is None:
                    raise UserError("Выбери родительскую задачу.")
                await interaction.response.send_modal(TaskFieldsModal(self, parent=parent))

            button.callback = add
            if not button.disabled:
                self.add_item(button)

        configure_task = discord.ui.Button(
            label="Открыть", emoji="📂", row=2, disabled=self.selected is None
        )

        async def open_task(interaction):
            if self.selected is None:
                raise UserError("Сначала выбери задачу.")
            view = TaskSettings(self.bot, self.user_id, self.selected, event_view=self)
            await replace_view(interaction, view)

        configure_task.callback = open_task
        if self.selected is not None:
            self.add_item(configure_task)

        expanded = self.selected in self.expanded
        expand = discord.ui.Button(
            label="Свернуть" if expanded else "Раскрыть",
            emoji="➖" if expanded else "🌿",
            row=2,
            disabled=self.selected not in parent_ids,
        )

        async def toggle_children(interaction):
            selected = self.selected
            if selected not in parent_ids:
                raise UserError("У выбранной задачи нет подзадач.")
            await interaction.response.defer()
            focus = selected
            if selected in self.expanded:
                self.expanded.remove(selected)
            else:
                self.expanded.add(selected)
                if len(page_rows) == TASK_PAGE_SIZE and page_rows[-1][0]["id"] == selected:
                    focus = next(
                        (task["id"] for task in self.rows if task["parent_id"] == selected),
                        selected,
                    )
            refreshed = await self.render(focus_task_id=focus)
            await interaction.edit_original_response(embed=refreshed, view=self)

        expand.callback = toggle_children
        if self.selected in parent_ids:
            self.add_item(expand)
        closed_toggle = self.show_closed or len(tasks) > len(self.rows)
        if closed_toggle:
            add_closed_toggle(self, row=3)
        for emoji, delta in [("⬅️", -1), ("🔄", 0), ("➡️", 1)]:
            # Discord allows five components per row. Keep both page arrows.
            if delta == 0 and total > 1 and closed_toggle:
                continue
            button = discord.ui.Button(
                emoji=emoji,
                label="Обновить" if delta == 0 else None,
                row=3,
                disabled=(delta == -1 and self.page == 0)
                or (delta == 1 and self.page + 1 >= total),
            )

            async def turn(interaction, step=delta):
                await interaction.response.defer()
                self.page += step
                await interaction.edit_original_response(embed=await self.render(), view=self)

            button.callback = turn
            if total > 1 or delta == 0:
                self.add_item(button)
        if self.return_to is None:
            add_all_events_button(self, row=3, kind=entry_kind(event))
        else:
            add_back_button(
                self,
                self.return_to,
                label="К группе" if getattr(self.return_to, "group", None) else "Назад",
                row=3,
            )

        if entry_kind(event) != "event":
            if event["id"] < 0:
                embed.title = "📋 Без проекта · " + display_groups(event)
                return embed
            if event["project"]:
                send = discord.ui.Button(
                    label="Отправить проект",
                    emoji="📨",
                    row=2,
                    disabled=not any(task["state"] != "done" for task in self.rows),
                )

                async def send_project(interaction):
                    from .deliveries import ProjectNotice

                    require_organizer(self.bot, interaction, user_id=self.user_id)
                    await interaction.response.send_modal(ProjectNotice(self))

                send.callback = send_project
                self.add_item(send)
                await add_event_stage(self, event, row=4)
                actions = discord.ui.Button(label="Действия проекта", emoji="⚙️", row=3)

                async def project_actions(i):
                    await replace_view(i, EventActions(self))

                actions.callback = project_actions
                self.add_item(actions)
            return embed
        await add_event_stage(self, event, row=4)
        actions = discord.ui.Button(label="Действия события", emoji="⚙️", row=3)

        async def open_actions(interaction):
            await replace_view(interaction, EventActions(self))

        actions.callback = open_actions
        self.add_item(actions)
        if event["state"] == "done":
            from .feedback_setup import EventFeedbackView

            async def open_feedback(interaction):
                require_organizer(self.bot, interaction, user_id=self.user_id)
                await replace_view(interaction, EventFeedbackView(self))

            button = discord.ui.Button(label="Отзывы", emoji="💬", row=2)
            button.callback = open_feedback
            self.add_item(button)
        if event["discord_id"] and event["state"] != "canceled":
            url = native_event_url(self.bot, event["discord_id"])
            if sum(c.row == 2 for c in self.children) >= 5:
                embed.url = url
            else:
                self.add_item(discord.ui.Button(label="Открыть в Discord", url=url, row=2))
        return embed


async def send_tasks(bot, interaction, event_id):
    require_organizer(bot, interaction)
    view = TaskView(bot, interaction.user.id, event_id)
    await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)


class CancelEventPrompt(SafeView):
    def __init__(self, card, *, archive=False, restore=False):
        self.archive, self.restore = archive, restore
        super().__init__(card.bot, card.user_id)
        self.card = card
        add_back_button(self, card, label="Назад", row=0, close=True)

    @discord.ui.button(label="Отменить событие", style=discord.ButtonStyle.danger, row=0)
    async def confirm(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        if not await consume_confirmation(self, interaction):
            return
        if self.archive:
            await self.bot.planner.archive_event(
                self.card.event_id, self.user_id, unpublished_only=True
            )
            await interaction.edit_original_response(
                content="Карточка в архиве.", embed=None, view=None
            )
            return
        if self.restore:
            async with self.bot.roles.lock:
                await self.bot.planner.restore_canceled_event(self.card.event_id, self.user_id)
        else:
            await self.bot.roles.cancel_event(self.card.event_id, self.user_id)
        await interaction.edit_original_response(embed=await self.card.render(), view=self.card)


async def add_event_stage(view, event, *, row):
    """Use the same transitions on the event card and its settings page."""
    state = event["state"]
    native = bool(event["discord_id"])
    stages = []
    if (
        state == "done"
        and entry_kind(event) == "event"
        and await view.bot.db.one(
            "SELECT 1 FROM event_closures WHERE event_id=? AND recorded_at IS NOT NULL",
            (view.event_id,),
        )
    ):
        return
    if state == "canceled":
        stages.append(("restore", "Восстановить"))
    elif not native or state in ("draft", "planning", "ready"):
        stages.extend([("draft", "В планах"), ("planning", "В работе")])
    if state not in ("canceled", "done"):
        if entry_kind(event) == "event" and not native and state in ("draft", "planning", "ready"):
            stages.append(("announce", "Анонсировать в Discord"))
        stages.append(("done", "Завершить"))
        if state != "live" or not native:
            stages.append(("canceled", "Отменить"))
    elif state == "done" and entry_kind(event) == "event":
        stages.append(("done", "Сверить явку"))
    if not stages:
        return
    menu = SearchableSelect(
        placeholder={"event": "Статус события", "project": "Статус проекта", "meet": "Статус мита"}[
            entry_kind(event)
        ],
        row=row,
        options=[
            discord.SelectOption(
                label=label,
                value=key,
                emoji={
                    "draft": "🗓️",
                    "planning": "🔧",
                    "done": "✅",
                    "canceled": "❌",
                    "announce": "📣",
                    "restore": "↩️",
                }[key],
                default=key in ("draft", "planning") and event_stage(state) == key,
            )
            for key, label in stages
        ],
    )

    async def change(interaction):
        require_organizer(view.bot, interaction, user_id=view.user_id)
        target = menu.values[0]
        current = await view.bot.planner.event(view.event_id)
        if not current or any(current[k] != event[k] for k in ("side", "state", "discord_id")):
            raise UserError("Событие изменилось. Обнови карточку.")
        if target == "announce":
            from .notifications import post_preferences

            await interaction.response.send_modal(
                CardAnnouncement(view, current, await post_preferences(view.bot.db))
            )
            return
        if target in ("canceled", "restore"):
            restore = target == "restore"
            prompt = CancelEventPrompt(view, restore=restore)
            verb = "Восстановить" if restore else "Отменить"
            prompt.confirm.label = f"{verb} {ENTRY_NAMES[entry_kind(current)]}"
            await interaction.response.edit_message(
                embed=discord.Embed(
                    title=f"{prompt.confirm.label} #{view.event_id}?",
                    description=escaped(current["title"])
                    + (
                        "\nКарточка вернётся в планы. Событие можно анонсировать заново."
                        if restore and native
                        else "\nКарточка вернётся в планы."
                        if restore
                        else ""
                    ),
                    color=0xD95757,
                ),
                view=prompt,
            )
            return
        if target == "done" and entry_kind(current) == "meet":
            from .meetings import MeetingMinutesForm

            await interaction.response.send_modal(MeetingMinutesForm(view, current))
            return
        if target == "done" and current["side"] == "MEM":
            from .community_ui import AttendanceView

            await interaction.response.defer()
            entry, candidates = await view.bot.roles.preview_attendance(view.event_id)
            panel = AttendanceView(view.bot, view.user_id, entry, candidates, return_to=view)
            await interaction.edit_original_response(embed=await panel.render(), view=panel)
            return
        await interaction.response.defer()
        await view.bot.planner.edit_event(view.event_id, view.user_id, state=target)
        await interaction.edit_original_response(embed=await view.render(), view=view)

    menu.callback = change
    view.add_item(menu)


class EventActions(SafeView):
    def __init__(self, card):
        super().__init__(card.bot, card.user_id)
        self.card = card
        self.event_id = card.event_id

    async def render(self):
        event = await self.bot.planner.event(self.event_id)
        if not event:
            raise UserError("Событие уже в архиве.")
        kind = entry_kind(event)
        meet = kind == "meet"
        name = ENTRY_NAMES[kind].capitalize()
        team = "Приглашённые" if meet else "Ответственные"
        embed = discord.Embed(
            title=f"{name} {task_code(event, event['side'])} · {event['title']}"[:256],
            description=f"**{event['side']} · {EVENT_STATES[event['state']]}**\n"
            f"{team} · {display_people(event, limit=8)}",
            color=0xA878FF,
        )
        self.clear_items()
        await add_event_stage(self, event, row=0)
        if (
            event["side"] == "ADM"
            and kind in ("meet", "project")
            and event["state"] not in ("done", "canceled")
        ):
            from .adm_notices import add_controls

            await add_controls(self, embed, "event", self.event_id, 2, project=not meet)

        async def people(interaction):
            current = await self.bot.planner.event(self.event_id)
            if not current:
                raise UserError("Событие уже в архиве.")
            await interaction.response.send_modal(EventPeopleModal(self, current))

        async def journal(interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            view = AuditView(self.bot, self.user_id, self.event_id)
            await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

        async def clone(interaction):
            from .clone_ui import open_clone

            await open_clone(interaction, self, "event")

        async def reminders(interaction):
            require_organizer(self.bot, interaction, user_id=self.user_id)
            current = await self.bot.planner.event(self.event_id)
            if current is None:
                raise UserError("Событие уже в архиве.")
            await interaction.response.send_modal(EventReminderForm(self, current))

        if kind != "project":
            custom = event["reminder_offsets"]
            embed.add_field(
                name="🔔 До старта",
                value=reminder_timing(json.loads(custom)).capitalize()
                if custom
                else "По правилам группы",
                inline=False,
            )
        for label, emoji, callback in (
            (
                "Организатор и участники" if meet else "Ответственные",
                "👥",
                people,
            ),
            ("Клонировать", "📋", clone),
            ("Заметки", "📝", journal),
            ("Напоминания", "🔔", reminders),
        ):
            if kind == "project" and callback == reminders:
                continue
            button = discord.ui.Button(label=label, emoji=emoji, row=1)
            button.callback = callback
            self.add_item(button)
        if kind == "event":
            from .feedback_setup import EventFeedbackView

            async def feedback(interaction):
                require_organizer(self.bot, interaction, user_id=self.user_id)
                await replace_view(interaction, EventFeedbackView(self))

            button = discord.ui.Button(label="Отзывы", emoji="💬", row=1)
            button.callback = feedback
            self.add_item(button)
        edit_event = discord.ui.Button(label=f"Редактировать {ENTRY_NAMES[kind]}", emoji="✏️", row=3)

        async def edit(interaction):
            current = await self.bot.planner.event(self.event_id)
            if not current:
                raise UserError("Событие уже в архиве.")
            await interaction.response.send_modal(EventFieldsModal(self.card, current))

        edit_event.callback = edit
        self.add_item(edit_event)
        deadline = discord.ui.Button(label=f"Дедлайн {ENTRY_GENITIVE[kind]}", emoji="⏳", row=3)

        async def edit_deadline(interaction):
            current = await self.bot.planner.event(self.event_id)
            if not current:
                raise UserError("Событие уже в архиве.")
            await interaction.response.send_modal(
                EventDeadlineModal(self.card, current["deadline"], kind=kind)
            )

        deadline.callback = edit_deadline
        self.add_item(deadline)

        groups = discord.ui.Button(label="Группы", row=3)

        async def edit_groups(interaction):
            await replace_view(interaction, EventGroupsView(self.card))

        groups.callback = edit_groups
        self.add_item(groups)

        if kind == "event" and event["state"] not in ("done", "canceled"):
            from .reputation_ui import AdmissionForm

            async def admission(i):
                require_organizer(self.bot, i, user_id=self.user_id)
                await i.response.send_modal(AdmissionForm(self))

            button = discord.ui.Button(label="Допуск", emoji="🎟️", row=3)
            button.callback = admission
            self.add_item(button)
        if kind in ("meet", "project"):
            archive = discord.ui.Button(label="В архив", row=3)

            async def archive_item(i):
                prompt = CancelEventPrompt(self, archive=True)
                prompt.confirm.label = "Подтвердить архивирование"
                await i.response.edit_message(
                    embed=discord.Embed(
                        title=f"Убрать {ENTRY_NAMES[kind]} в архив?",
                        description=escaped(event["title"]),
                    ),
                    view=prompt,
                )

            archive.callback = archive_item
            self.add_item(archive)
        if kind == "event":
            from .event_sync import controls, diff_embed, latest

            if await latest(self.bot.db, self.event_id):
                button = discord.ui.Button(label="Изменения Discord", emoji="🔄", row=2)

                async def show_sync(i):
                    require_organizer(self.bot, i, user_id=self.user_id)
                    notice = await latest(self.bot.db, self.event_id)
                    if not notice:
                        raise UserError("Все изменения уже обработаны.")
                    await i.response.send_message(
                        embed=diff_embed(notice),
                        view=controls(notice["id"]),
                        ephemeral=True,
                    )

                button.callback = show_sync
                self.add_item(button)
        add_back_button(self, self.card, label="Назад", row=2)
        return embed


class EventReminderForm(discord.ui.Modal, title="Напоминания до старта"):
    def __init__(self, view, event):
        super().__init__(timeout=600)

        self.view = view
        custom = event["reminder_offsets"]
        self.intervals = discord.ui.TextInput(
            required=False,
            max_length=240,
            placeholder=EXAMPLE,
            default=", ".join(f"{n} мин" for n in json.loads(custom)) if custom else None,
        )
        self.add_item(
            discord.ui.Label(
                text="Интервалы",
                component=self.intervals,
                description="Числа — минуты, 0 — в момент начала. Пусто — по умолчанию.",
            )
        )

    async def on_submit(self, interaction):
        view = self.view
        require_organizer(view.bot, interaction, user_id=view.user_id)
        offsets = event_offsets(str(self.intervals))
        await interaction.response.defer()
        await view.bot.planner.set_event_reminders(view.event_id, view.user_id, offsets)
        await interaction.edit_original_response(embed=await view.render(), view=view)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class EventFieldsModal(discord.ui.Modal):
    def __init__(self, card, event):
        name = ENTRY_NAMES[entry_kind(event)]
        super().__init__(title=f"Редактировать {name} #{event['id']}", timeout=600)
        self.card = card
        tz = card.bot.config.timezone
        self.initial = {
            "title": event["title"],
            "description": event["description"],
            "starts": datetime_input(event["starts"], tz) if event["starts"] is not None else "",
        }
        self.fields = {}
        for key, label, limit, required, hint in (
            ("title", "Название", EVENT_TITLE_LIMIT, True, "Например, встреча команды"),
            (
                "description",
                "Описание",
                EVENT_DESCRIPTION_LIMIT,
                True,
                "Тема, программа или цель",
            ),
            ("starts", "Начало", 40, False, "Например, 20.4 19:00. Пусто — без расписания."),
        ):
            field = discord.ui.TextInput(
                default=self.initial[key] or None,
                required=required,
                placeholder=hint,
                max_length=limit,
                style=(
                    discord.TextStyle.paragraph if key == "description" else discord.TextStyle.short
                ),
            )
            self.fields[key] = field
            self.add_item(discord.ui.Label(text=label, component=field))

    async def on_submit(self, interaction):
        card = self.card
        bot = card.bot
        require_organizer(bot, interaction, user_id=card.user_id)
        changes = {}
        for key, field in self.fields.items():
            value = str(field).strip()
            if value != self.initial[key]:
                if key in ("starts", "ends"):
                    value = parse_event_datetime(value, bot.config.timezone, end=key == "ends")
                changes[key] = value
        await interaction.response.defer(ephemeral=True, thinking=interaction.message is None)
        if changes:
            await bot.roles.edit_calendar_event(
                card.event_id,
                interaction.user.id,
                notify=True,
                **changes,
            )
        await refresh_card(card, interaction, "Событие обновлено." if changes else "Без правок.")

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class EventDeadlineModal(discord.ui.Modal, title="Дедлайн события"):
    def __init__(self, card, deadline, *, kind="event"):
        super().__init__(title=f"Дедлайн {ENTRY_GENITIVE[kind]}", timeout=600)
        self.card = card
        tz = card.bot.config.timezone
        self.due = discord.ui.TextInput(
            default=datetime_input(deadline, tz) if deadline is not None else None,
            placeholder="Например, 20.4 или 20.4 19:00",
            required=False,
            max_length=40,
        )
        self.add_item(
            discord.ui.Label(
                text="Срок выполнения",
                description="Дата без времени означает до 23:59. Пустое поле снимает дедлайн.",
                component=self.due,
            )
        )

    async def on_submit(self, interaction):
        card = self.card
        require_organizer(card.bot, interaction, user_id=card.user_id)
        deadline = parse_deadline(str(self.due), card.bot.config.timezone)
        await interaction.response.defer()
        await card.bot.planner.edit_event(card.event_id, interaction.user.id, deadline=deadline)
        await refresh_card(card, interaction, "Дедлайн обновлён.")

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


def native_event_url(bot, native_id):
    return discord_event_url(bot.config.guild_id, native_id)


class CardAnnouncement(discord.ui.Modal, title="1 из 2 · Подтвердить параметры анонса"):
    def __init__(self, card, event, post):
        super().__init__(timeout=600)
        from .setup_wizard import channel_select

        self.card, self.event, self.role = card, event, post[1]
        self.voice = channel_select(
            [discord.ChannelType.voice, discord.ChannelType.stage_voice],
            getattr(card.bot.config, "voice_channel_id", None),
        )
        self.post = channel_select(list(TEXT_CHANNEL_TYPES), post[0])
        for selector, label in (
            (self.voice, "Где пройдёт событие"),
            (self.post, "Куда отправить анонс"),
        ):
            selector.required = True
            selector.min_values = 1
            self.add_item(discord.ui.Label(text=label, component=selector))
        self.add_item(
            discord.ui.TextDisplay(
                "Подтверди параметры. На следующем шаге появится предпросмотр публикации."
            )
        )

    async def on_submit(self, interaction):
        card = self.card
        require_organizer(card.bot, interaction, user_id=card.user_id)
        await interaction.response.defer()
        entry = await card.bot.planner.event(card.event_id)
        if not entry or any(
            entry[k] != self.event[k]
            for k in ("side", "state", "starts", "ends", "description", "title", "discord_id")
        ):
            raise UserError("Карточка изменилась. Открой её заново.")
        voice = selected_channel(self.voice)
        post = (selected_channel(self.post), self.role)
        card.bot.roles.publication_options(entry, None, voice)
        await publication_destination(card.bot, interaction.guild, *post, actor=interaction.user)
        view = PublishConfirmation(
            card.bot, card.user_id, entry, voice_id=voice, location=None, cover=None, post=post
        )
        embed = view.render()
        embed.set_footer(text="2 из 2 · Подтверди отправку в Discord")
        await interaction.edit_original_response(embed=embed, view=view)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class PublishConfirmation(SafeView):
    def __init__(
        self, bot, user_id, event, *, voice_id, location, cover, post, scheduled_start=None
    ):
        super().__init__(bot, user_id)
        self.event = event
        self.scheduled_start = scheduled_start if scheduled_start is not None else event["starts"]
        self.voice_id = voice_id
        self.location = location
        self.cover = cover
        self.post = post

    def render(self):
        channel_id, role_id = self.post
        mention = f"с упоминанием <@&{role_id}>" if role_id else "без упоминания"
        venue = f"<#{self.voice_id}>" if self.voice_id else escaped(self.location)
        description = escaped(self.event["description"])
        return discord.Embed(
            title="Опубликовать событие в Discord?",
            description=(
                "Событие станет видно участникам сервера с доступом к нему. "
                "Julian также отправит пост в указанный канал.\n\n"
                f"**{escaped(self.event['title'])}** · <t:{self.scheduled_start}:F>\n"
                f"Голосовой канал · {venue}\n"
                f"Пост в <#{channel_id}> {mention}." + (f"\n\n{description}" if description else "")
            ),
            color=0xA878FF,
        )

    @discord.ui.button(label="Подтвердить публикацию", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        if not await consume_confirmation(self, interaction, replay_ok=True):
            return
        channel, _ = await publication_destination(
            self.bot, interaction.guild, *self.post, actor=interaction.user
        )
        from .settings import read_cover

        image = await read_cover(self.cover) if self.cover is not None else None
        expected = {
            key: self.event[key]
            for key in (
                "title",
                "description",
                "starts",
                "ends",
                "open_end",
                "discord_id",
                "state",
            )
        }
        native_id = await self.bot.roles.announce(
            self.event["id"],
            self.location,
            self.user_id,
            channel_id=self.voice_id,
            image=image,
            post=self.post,
            expected=expected,
            scheduled_start=self.scheduled_start,
        )
        result = await self.bot.notifier.post_announcement(native_id)
        link = native_event_url(self.bot, native_id)
        status = {
            "sent": f"Пост отправлен в {channel.mention}.",
            "pending": "Пост в очереди. Если не появится, проверь доступ Julian к каналу и роли.",
            "sending": "Пост отправляется.",
            "skipped": "Событие отменено, пост снят с отправки.",
        }.get(result, "Доставка поста не подтверждена. Проверь канал.")
        await interaction.edit_original_response(
            content=f"Событие опубликовано. {link}\n{status}", embed=None, view=None
        )

    @discord.ui.button(label="Отмена")
    async def cancel(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        if await consume_confirmation(self, interaction):
            await interaction.edit_original_response(
                content="Публикация отменена.", embed=None, view=None
            )


class ReminderSettingsModal(SearchableModal):
    def __init__(self, bot, user_id, kind, settings, *, wizard=None):
        self.wizard = wizard
        super().__init__(title=REMINDER_TYPES[kind], timeout=600)
        self.bot, self.user_id, self.kind = bot, user_id, kind
        native = kind == "discord"
        choices = dict(REMINDER_OFFSETS)
        if kind in ("discord", "internal"):
            choices[0] = "В момент начала"
        self.offsets = SearchableSelect(
            min_values=1 if native else 0,
            required=native,
            max_values=len(choices),
            options=[
                discord.SelectOption(
                    label=label, value=str(minutes), default=minutes in settings["offsets"]
                )
                for minutes, label in choices.items()
            ],
        )
        self.channel = discord.ui.ChannelSelect(
            channel_types=TEXT_CHANNEL_TYPES,
            required=not native,
            min_values=0 if native else 1,
            default_values=[
                discord.SelectDefaultValue(
                    id=settings["channel_id"], type=discord.SelectDefaultValueType.channel
                )
            ]
            if settings["channel_id"]
            else [],
        )
        self.add_item(discord.ui.Label(text="Когда напоминать", component=self.offsets))
        self.add_item(
            discord.ui.Label(
                text="Канал",
                component=self.channel,
                description=(
                    "Без выбора Julian возьмёт канал поста или его сохранённый канал."
                    if native
                    else "В общем канале для событий ADM видны только время и тип напоминания."
                ),
            )
        )
        self.role = discord.ui.RoleSelect(
            min_values=0,
            required=False,
            default_values=[
                discord.SelectDefaultValue(
                    id=settings["role_id"], type=discord.SelectDefaultValueType.role
                )
            ]
            if settings["role_id"]
            else [],
        )
        self.add_item(
            discord.ui.Label(
                text="Роль участников",
                component=self.role,
                description="Для событий Discord без выбора используется роль участия.",
            )
        )
        if kind in EVENT_REMINDERS:
            self.delivery = delivery_select(settings.get("send_dm", False))
            self.add_item(
                discord.ui.Label(
                    text="Доставка",
                    component=self.delivery,
                    description="ЛС о событии Discord получают записавшиеся с нужной ролью.",
                )
            )
        if not native:
            self.user = discord.ui.UserSelect(
                min_values=0,
                required=False,
                default_values=default_users([settings["user_id"]]) if settings["user_id"] else [],
            )
            self.add_item(discord.ui.Label(text="Участник для упоминания", component=self.user))

    async def search_access(self, interaction):
        if self.wizard:
            self.wizard.check(interaction)
        else:
            from .access import require_setup

            require_setup(self.bot, interaction)
            if interaction.user.id != self.user_id:
                raise UserError("Открой собственную настройку.")

    async def on_submit(self, interaction):
        await self.search_access(interaction)
        if not self.offsets.values and self.kind != "discord":
            await self.bot.notifier.disable(self.kind, actor=interaction.user.id)
            await interaction.response.send_message("Правило выключено.", ephemeral=True)
            return
        channel_id = selected_channel(self.channel)
        native = self.kind == "discord"
        role_id = self.role.values[0].id if self.role.values else None
        users = [] if native else selected_people(interaction, self.user.values)
        audience = role_id or (self.bot.config.event_role_id if native else None)
        if audience == interaction.guild_id:
            raise UserError("Выберите отдельную роль участников.")
        if channel_id:
            resolve = event_destination if self.kind in EVENT_REMINDERS else destination
            resolve(interaction.guild, channel_id, audience, actor=interaction.user)
        await self.bot.notifier.configure(
            self.kind,
            list(map(int, self.offsets.values)),
            actor=interaction.user.id,
            channel_id=channel_id,
            role_id=role_id,
            user_id=users[0] if users else None,
            send_dm=self.kind in EVENT_REMINDERS and self.delivery.values == ["both"],
        )
        await interaction.response.send_message("Настройки напоминаний сохранены.", ephemeral=True)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class EventPeopleModal(discord.ui.Modal):
    def __init__(self, card, event):
        super().__init__(
            title="Команда мита" if entry_kind(event) == "meet" else "Ответственные", timeout=600
        )
        self.card = card
        self.revision = event["meeting_revision"]
        self.people = assignment_select(event)
        self.lead = None
        if entry_kind(event) == "meet":
            lead = event["lead_id"] or event["creator_id"] or event["owner_id"] or card.user_id
            self.lead = discord.ui.UserSelect(default_values=default_users([lead]), required=True)
            self.add_item(discord.ui.Label(text="Организатор мита", component=self.lead))
        self.add_item(
            discord.ui.Label(
                text="Приглашённые" if self.lead else "Ответственные",
                component=self.people,
                description="Выбери людей и роли в одном списке.",
            )
        )

    async def on_submit(self, interaction):
        card = self.card
        require_organizer(card.bot, interaction, user_id=card.user_id)
        people, roles = selection(interaction, self.people.values)
        lead = selected_people(interaction, self.lead.values)[0] if self.lead else ...
        await interaction.response.defer(ephemeral=True, thinking=interaction.message is None)
        await card.bot.planner.edit_event(
            card.event_id,
            interaction.user.id,
            assignees=people,
            roles=roles,
            lead=lead,
            expected_team=self.revision,
        )
        await refresh_card(
            card,
            interaction,
            "Состав мита сохранён. Для нового состава нажми «Пригласить»."
            if self.lead
            else "Ответственные сохранены.",
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class CalendarLauncher(SafeView):
    @discord.ui.button(label="Открыть календарь", style=discord.ButtonStyle.primary)
    async def calendar(self, interaction, button):
        await interaction.response.defer()
        view = MonthView(self.bot, interaction.user.id)
        await interaction.edit_original_response(embed=await view.render(), view=view)


class PublicPanel(discord.ui.View):
    """Keep previously posted calendar buttons usable until an organizer removes them."""

    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="Открыть календарь",
        style=discord.ButtonStyle.primary,
        custom_id="eventops:calendar:v1",
    )
    async def calendar(self, interaction, button):
        if not organizer(self.bot, interaction):
            await interaction.response.defer()
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        row = await self.bot.db.one(
            "SELECT 1 FROM panels WHERE message_id=?", (interaction.message.id,)
        )
        if not row:
            raise UserError("Плашка удалена из списка. Вызови /с календарь.")
        await send_month(self.bot, interaction)

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)


class MonthView(SafeView):
    completed = False

    def __init__(self, bot, user_id):
        super().__init__(bot, user_id)
        self.month = datetime.now(bot.config.timezone).date().replace(day=1)
        self.page = 0

    async def render(self):
        tz = self.bot.config.timezone
        first = self.month
        last = first.replace(day=28) + timedelta(days=4)
        last = last.replace(day=1)
        a, b = (
            int(datetime.combine(d, datetime.min.time(), tz).timestamp()) for d in (first, last)
        )
        rows = await self.bot.planner.list_events(a, b, private=True, completed=self.completed)
        days = set()
        for item in rows:
            start = datetime.fromtimestamp(item["starts"], tz).date()
            end = datetime.fromtimestamp(item["ends"] - 1, tz).date()
            if item.get("open_end") and item["state"] == "live":
                end = last - timedelta(days=1)
            for i in range(
                (max(start, first) - first).days,
                (min(end, last - timedelta(days=1)) - first).days + 1,
            ):
                days.add(i + 1)
        grid = [" Пн  Вт  Ср  Чт  Пт  Сб  Вс"]
        for week in calendar.Calendar().monthdayscalendar(first.year, first.month):
            grid.append(" ".join(f"{d:2}{'*' if d in days else ' '}" if d else "   " for d in week))
        names = "Январь Февраль Март Апрель Май Июнь Июль Август Сентябрь Октябрь Ноябрь Декабрь"
        embed, self.page, total = calendar_embed(rows, tz, private=True, page=self.page)
        embed.title = f"📅 {names.split()[first.month - 1]} {first.year}"
        agenda = embed.description
        embed.description = "```\n" + "\n".join(grid) + "\n```\nЗвёздочкой отмечены дни событий."
        if rows:
            # Keep long agendas inside Discord's field limit without splitting an event.
            for entry in agenda.split("\n\n"):
                embed.add_field(
                    name="Расписание" if not embed.fields else "\u200b",
                    value=entry[:1024],
                    inline=False,
                )
        else:
            embed.set_footer(text=f"В этом месяце событий нет · {tz.key}")
        self.clear_items()
        add_event_picker(self, rows, in_place=True)

        async def today(interaction):
            self.month = datetime.now(tz).date().replace(day=1)
            self.page = 0
            await replace_view(interaction, self)

        current = discord.ui.Button(label="Текущий месяц", emoji="📍", row=1)
        current.callback = today
        self.add_item(current)
        for label, months, pages in [
            ("‹ Месяц", -1, 0),
            ("Месяц ›", 1, 0),
            ("‹ События", 0, -1),
            ("События ›", 0, 1),
        ]:
            if pages and total == 1:
                continue
            button = discord.ui.Button(
                label=label,
                row=1,
                disabled=(pages < 0 and self.page == 0 or pages > 0 and self.page + 1 >= total),
            )

            async def turn(interaction, offset=months, step=pages):
                await interaction.response.defer()
                if offset:
                    self.month = (last if offset > 0 else first - timedelta(days=1)).replace(day=1)
                    self.page = 0
                else:
                    self.page += step
                await interaction.edit_original_response(embed=await self.render(), view=self)

            button.callback = turn
            self.add_item(button)
        done = discord.ui.Button(
            label="К текущим" if self.completed else "Завершённые и отменённые", row=2
        )

        async def toggle_done(i):
            self.completed = not self.completed
            self.page = 0
            await replace_view(i, self)

        done.callback = toggle_done
        self.add_item(done)
        add_all_events_button(self, row=2)
        groups = discord.ui.Button(label="Группы", row=2)

        async def open_groups(interaction):
            await replace_view(interaction, GroupsView(self.bot, self.user_id, return_to=self))

        groups.callback = open_groups
        self.add_item(groups)
        return embed


def add_event_picker(view, rows, *, in_place=False):
    if not rows:
        return
    options = [
        discord.SelectOption(
            label=r["title"][:100],
            value=str(r["id"]),
            description=(
                f"{task_code(r, r['side'])} · {stamp(r['starts'], view.bot.config.timezone)}"
                if r["starts"] is not None
                else f"{task_code(r, r['side'])} · Без расписания"
            ),
        )
        for r in rows
    ]
    first = view.page * PAGE_SIZE
    select = SearchableSelect(
        placeholder={
            "meet": "Открыть мит",
            "project": "Открыть проект",
            "event": "Открыть событие",
        }.get(getattr(view, "kind", None), "Открыть запись"),
        row=0,
        options=options[first : first + PAGE_SIZE],
        search_options=options,
    )

    async def choose(interaction, value):
        event_id = int(value)
        if in_place:
            card = TaskView(
                view.bot,
                view.user_id,
                event_id,
                return_to=view,
                tasks_only=getattr(view, "kind", None) == "project",
            )
            await replace_view(interaction, card)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await send_tasks(view.bot, interaction, event_id)

    select.navigate(choose)
    view.add_item(select)


async def send_month(bot, interaction):
    require_organizer(bot, interaction)
    view = MonthView(bot, interaction.user.id)
    await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)


def add_all_events_button(view, *, row, kind="event"):
    button = discord.ui.Button(
        label={"event": "Все события", "meet": "Все миты", "project": "Все проекты"}[kind], row=row
    )

    async def open_list(interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await send_event_list(view.bot, interaction, kind=kind)

    button.callback = open_list
    view.add_item(button)


async def post_notice(interaction, channel_id, user_ids, notice, *, side, organizer_role):
    guild = interaction.guild
    channel = guild.get_channel(channel_id) if channel_id else None
    if not isinstance(channel, discord.TextChannel) or channel.type not in TEXT_CHANNEL_TYPES:
        raise UserError("Нужен текстовый канал. Выбери его и попробуй ещё раз.")
    if side == "ADM" and not staff_channel(guild, channel, organizer_role):
        raise UserError("Для события ADM выбери закрытый канал организаторов.")
    permissions = channel.permissions_for(interaction.user)
    if not permissions.view_channel or not permissions.send_messages:
        raise UserError("У тебя нет права писать в этот канал.")
    members = []
    for user_id in user_ids:
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.HTTPException as exc:
                raise UserError(f"Не нашёл участника <@{user_id}> на сервере.") from exc
        if member.bot or not channel.permissions_for(member).view_channel:
            raise UserError(f"<@{user_id}> должен видеть выбранный канал и быть участником.")
        members.append(member)
    tags = user_tags(user_ids)
    if isinstance(notice, discord.Embed):
        content, embed = tags or None, notice
    else:
        content, embed = (f"{tags}, {notice}" if tags else notice), None
    allowed_mentions = discord.AllowedMentions(
        everyone=False, roles=False, users=members, replied_user=False
    )
    try:
        await channel.send(content, embed=embed, allowed_mentions=allowed_mentions)
    except discord.Forbidden as exc:
        raise UserError("Discord не дал мне написать туда. Проверь мои права в канале.") from exc
    except discord.HTTPException as exc:
        log.warning("Could not post notice to channel %s: %s", channel_id, exc)
        raise UserError("Discord не принял сообщение.") from exc
    return channel


async def ping_assignees(bot, interaction, task_id, channel_id):
    task = await bot.planner.task(task_id)
    if not task:
        raise UserError("Задача не найдена. Открой событие заново.")
    people = audience_ids(interaction.guild, task)
    if not people:
        raise UserError("Сначала назначь ответственных.")
    deadline = (
        stamp(task["deadline"], bot.config.timezone) if task["deadline"] is not None else "пока нет"
    )
    address = "тебе" if len(people) == 1 else "вам"
    notice = (
        f"{address} задачка!\n"
        f"**{escaped(task['event_title'])}** · {escaped(task['title'])}\n"
        f"Дедлайн · {deadline}{assignment_line(task, detailed=True)}"
    )
    content = f"{user_tags(people)}, {notice}"
    if len(content.encode("utf-16-le")) > 4000:
        notice = discord.Embed(description=notice)
    return await post_notice(
        interaction,
        channel_id,
        people,
        notice,
        side=task["side"],
        organizer_role=bot.config.organizer_role_id,
    )


class TaskLinksModal(discord.ui.Modal):
    def __init__(self, card, task, related=()):
        super().__init__(title=f"Связи задачи #{task['id']}", timeout=600)
        self.card, self.task = card, task
        self.initial_related = sorted(related)
        self.parent_task = discord.ui.TextInput(
            default=str(task["parent_id"]) if task["parent_id"] is not None else None,
            required=False,
            placeholder="Например, #12",
            max_length=47,
        )
        self.prerequisite = discord.ui.TextInput(
            default=str(task["depends_on"]) if task["depends_on"] is not None else None,
            required=False,
            placeholder="Номер задачи, которую нужно сделать первой",
            max_length=47,
        )
        self.add_item(
            discord.ui.Label(
                text="Родительская задача",
                component=self.parent_task,
                description="Номер задачи из той же карточки. Пустое поле снимет связь.",
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Зависит от",
                component=self.prerequisite,
                description="Номер блокирующей задачи. В ADM можно указать задачу другого проекта.",
            )
        )

        if task["side"] == "ADM":
            self.related = discord.ui.TextInput(
                default=", ".join(map(str, self.initial_related)) or None,
                placeholder="Например, ADM-3РАЗ-12, 35",
                required=False,
                max_length=520,
            )
            self.add_item(discord.ui.Label(text="Относится к", component=self.related))

    async def on_submit(self, interaction):
        card = self.card
        require_organizer(card.bot, interaction, user_id=card.user_id)

        async def task_number(raw):
            if "-" not in raw:
                return event_number(raw)
            parts = raw.upper().split("-")
            if len(parts) != 3 or parts[0] != "ADM":
                return None
            import re

            token = re.fullmatch(r"([0-9]+)([^\W\d_]{0,3})", parts[1])
            if not token:
                return None
            digits = token[1]
            group, num = event_number(digits), event_number(parts[2])
            if not group or not num:
                return None
            target = await card.bot.planner.task(num)
            if (
                not target
                or target["side"] != "ADM"
                or target["group_no"] != group
                or (parts[1] != digits and raw.upper() != task_code(target))
            ):
                raise UserError("Код задачи изменился или задача недоступна.")
            return num

        changes = {}
        for key, old_key, field in (
            ("parent", "parent_id", self.parent_task),
            ("dependency", "depends_on", self.prerequisite),
        ):
            value = str(field).strip()
            number = await task_number(value) if value else None
            if value and not number:
                raise UserError("Укажи номер задачи, например #12, или оставь поле пустым.")
            if number != self.task[old_key]:
                changes[key] = number
        await interaction.response.defer(ephemeral=True, thinking=interaction.message is None)
        if self.task["side"] == "ADM":
            raw = str(self.related).replace(",", " ").split()
            others = [await task_number(part) for part in raw]
            if any(not num or num >= 2**63 for num in others):
                raise UserError("Укажи номера связанных задач через запятую.")
            if sorted(set(others)) != self.initial_related:
                changes["related"] = others
        if changes:
            await card.bot.planner.change_task(
                card.task_id, interaction.user.id, expected=self.task["revision"], **changes
            )
        await refresh_card(card, interaction, "Связи записал." if changes else "Без правок.")

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class TaskSettings(SafeView):
    def __init__(self, bot, user_id, task_id, *, event_view=None):
        super().__init__(bot, user_id)
        self.task_id = task_id
        self.event_view = event_view
        self.channel_id = None
        self.communication = False
        self.controls = tuple(self.children)

    @discord.ui.button(label="Переместить", emoji="📦", row=0)
    async def move(self, interaction, button):
        from .move_ui import Destinations

        require_organizer(self.bot, interaction, user_id=self.user_id)
        await replace_view(interaction, Destinations(self))

    @discord.ui.button(label="Клонировать", emoji="📋", row=0)
    async def clone(self, interaction, button):
        from .clone_ui import open_clone

        await open_clone(interaction, self, "task")

    @discord.ui.button(label="Уведомить", emoji="✉️", row=2)
    async def manual_notice(self, interaction, button):
        from .deliveries import TaskNotice

        require_organizer(self.bot, interaction, user_id=self.user_id)
        await interaction.response.send_modal(TaskNotice(self))

    async def load_task(self):
        task = await self.bot.planner.task(self.task_id)
        if not task:
            raise UserError("Задача не найдена. Открой событие заново.")
        return task

    async def render(self):
        self.clear_items()
        delivery = (self.manual_notice, self.channel, self.notify, self.problems, self.reminders)
        for control in self.controls:
            if control is self.back or (control in delivery) == self.communication:
                self.add_item(control)
        toggle = discord.ui.Button(
            label="К задаче" if self.communication else "Уведомления и заметки",
            emoji="📋" if self.communication else "🔔",
            row=4,
        )

        async def switch(interaction):
            require_organizer(self.bot, interaction, user_id=self.user_id)
            self.communication = not self.communication
            await replace_view(interaction, self)

        toggle.callback = switch
        self.add_item(toggle)
        task = await self.load_task()
        if not self.communication:
            add_task_stage(self, task, row=1)
        if task["side"] != "ADM":
            self.remove_item(self.move)
        activity = await self.bot.db.rows(
            "SELECT action, count(*) AS total FROM audit WHERE task_id=? "
            "AND action IN ('task.block','note') GROUP BY action",
            (self.task_id,),
        )
        counts = {r["action"]: r["total"] for r in activity}
        self.problems.label = f"Проблемы · {counts.get('task.block', 0)}"
        reminder = {"off": "выключены", "custom": "индивидуальные", "group": "из группы"}[
            task["reminder_mode"]
        ]
        deadline = (
            stamp(task["deadline"], self.bot.config.timezone)
            if task["deadline"] is not None
            else "Пока нет"
        )
        container = ("Проект" if task["project"] else "Мит") if task["side"] == "ADM" else "Событие"
        status = f"{TASK_STATES[task_stage(task)]} {TASK_STATE_LABELS[task_stage(task)]}"
        embed = discord.Embed(
            title=f"Задача #{task['id']} · {task['title']}",
            description=(
                f"**{container}** · #{task['event_id']} {escaped(task['event_title'])}\n"
                f"**Статус** · {status}\n"
                f"**Ответственные** · {display_people(task)}"
                f"{assignment_line(task, detailed=True)}\n"
                f"**Дедлайн** · {deadline}\n"
                f"**Напоминания** · {reminder}\n\n"
                "**Описание**\n"
            ),
            color=0xA878FF,
        )
        if task.get("mem_meeting"):
            embed.description = embed.description.replace("**Событие**", "**Мит MEM**", 1)
        if task["side"] == "ADM":
            embed.title = f"{task_code(task)} · {task['title']}"[:256]
            self.back.label = "К списку задач"
            if task["event_id"] < 0:
                embed.description = (
                    "**Без проекта** · "
                    + escaped(task["group_name"])
                    + "\n"
                    + embed.description.split("\n", 1)[1]
                )
            neighbors = await self.bot.planner.task_neighbors(task)
            if neighbors and not self.communication:
                jump = discord.ui.Button(label=f"Связанные задачи · {len(neighbors)}", row=4)

                async def navigate(i):
                    await replace_view(i, TaskNeighbors(self))

                jump.callback = navigate
                self.add_item(jump)
        links = []
        if task["parent_id"] is not None:
            links.append(f"Подзадача к #{task['parent_id']} · {escaped(task['parent_title'])}")
        if task["depends_on"] is not None:
            links.append(f"Зависит от #{task['depends_on']} · {escaped(task['dependency_title'])}")
        if task["side"] == "ADM":
            links = [
                f"{r['relation']} · {task_code(r, r['side'])} · {escaped(r['title'])}"
                for r in neighbors[:10]
            ]
        embed.add_field(name="Связи", value="\n".join(links) or "Нет связей.", inline=False)
        if task["problem"]:
            problem = escaped(task["problem"])
            if len(problem) > 1000:
                problem = problem[:995] + "…"
            embed.add_field(name="Текущая проблема", value=problem, inline=False)
        if self.channel_id:
            embed.add_field(name="Канал уведомления", value=f"<#{self.channel_id}>", inline=False)
        if task["side"] == "ADM" and task["state"] != "done":
            from .adm_notices import add_controls

            await add_controls(self, embed, "task", self.task_id, 2)
        description = escaped(task["description"]) or "Пока пусто."
        room = min(4096 - len(embed.description), 6000 - len(embed))
        embed.description += (
            description if len(description) <= room else description[: room - 1] + "…"
        )
        return embed

    @discord.ui.button(label="Поля задачи", emoji="✏️", row=0, style=discord.ButtonStyle.primary)
    async def fields(self, interaction, button):
        await interaction.response.send_modal(TaskFieldsModal(self, task=await self.load_task()))

    @discord.ui.button(label="Связи", emoji="🔗", row=0)
    async def links(self, interaction, button):
        task = await self.load_task()
        related = await self.bot.db.rows(
            "SELECT CASE WHEN first_id=? THEN second_id ELSE first_id END AS other FROM "
            "related_tasks WHERE first_id=? OR second_id=?",
            (self.task_id,) * 3,
        )
        await interaction.response.send_modal(
            TaskLinksModal(self, task, [r["other"] for r in related])
        )

    @discord.ui.button(label="К событию", emoji="↩️", row=0)
    async def back(self, interaction, button):
        await interaction.response.defer(ephemeral=True)
        task = await self.load_task()
        if self.event_view and self.event_view.event_id != task["event_id"]:
            self.event_view = None
        card = self.event_view or TaskView(
            self.bot, self.user_id, task["event_id"], tasks_only=True
        )
        from .live_tasks import track_panel

        message = await interaction.edit_original_response(
            embed=await card.render(focus_task_id=self.task_id), view=card
        )
        track_panel(card, message)

    @discord.ui.button(label="Напоминания", emoji="🔔", row=2)
    async def reminders(self, interaction, button):
        from .task_reminders import ReminderForm

        require_organizer(self.bot, interaction, user_id=self.user_id)
        await interaction.response.send_modal(
            await ReminderForm.for_task(self, await self.load_task())
        )

    @discord.ui.button(label="Проблемы", emoji="⚠️", row=4)
    async def problems(self, interaction, button):
        await self.open_journal(interaction, "problems")

    async def open_journal(self, interaction, selected_filter):
        await interaction.response.defer(ephemeral=True, thinking=True)
        task = await self.load_task()
        view = AuditView(
            self.bot,
            self.user_id,
            task["event_id"],
            task_id=self.task_id,
            selected_filter=selected_filter,
        )
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder="Канал для сообщения ответственным",
        row=3,
        channel_types=list(TEXT_CHANNEL_TYPES),
    )
    async def channel(self, interaction, select):
        self.channel_id = selected_channel(select)
        await interaction.response.edit_message(embed=await self.render(), view=self)

    @discord.ui.button(label="Отправить с тегом", emoji="📣", row=4)
    async def notify(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = await ping_assignees(self.bot, interaction, self.task_id, self.channel_id)
        await interaction.followup.send(
            f"Сообщение отправлено в {channel.mention}.", ephemeral=True
        )


def add_task_stage(view, task, *, row):
    task_id = task["id"]
    current = task_stage(task)
    menu = SearchableSelect(
        placeholder=f"Статус задачи · {TASK_STATE_LABELS[current]}",
        row=row,
        options=[
            discord.SelectOption(
                label=TASK_STATE_LABELS[state],
                value=state,
                emoji="❌" if state == "canceled" else TASK_STATES[state],
                default=state == ("completed" if current == "done" else current),
            )
            for state in ("todo", "doing", "blocked", "completed", "canceled")
        ],
    )

    async def change(interaction):
        require_organizer(view.bot, interaction, user_id=view.user_id)
        if isinstance(view, TaskView) and view.selected != task_id:
            raise UserError("Выбранная задача изменилась. Открой её статус заново.")
        target = menu.values[0]
        if target == "canceled":
            await confirm_task_cancel(view, task_id, interaction)
        elif target == "blocked":
            await interaction.response.send_modal(
                JournalEntryModal(
                    view,
                    task["event_id"],
                    task_id=task_id,
                    problem=True,
                    current_problem=task["problem"],
                )
            )
        else:
            await interaction.response.defer()
            await view.bot.planner.change_task(task_id, interaction.user.id, state=target)
            await interaction.edit_original_response(embed=await view.render(), view=view)

    menu.callback = change
    view.add_item(menu)


async def confirm_task_cancel(card, task_id, interaction):
    require_organizer(card.bot, interaction, user_id=card.user_id)
    await interaction.response.edit_message(
        embed=discord.Embed(title=f"Отменить задачу #{task_id}?", color=0xD95757),
        view=ConfirmCancellation(card, task_id),
    )


class ConfirmCancellation(SafeView):
    def __init__(self, card, task_id):
        super().__init__(card.bot, card.user_id)
        self.card = card
        self.task_id = task_id
        add_back_button(self, card, label="Назад", row=0, close=True)

    @discord.ui.button(label="Подтвердить отмену", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        if not await consume_confirmation(self, interaction):
            return
        await self.bot.planner.change_task(self.task_id, self.user_id, state="canceled")
        await interaction.edit_original_response(embed=await self.card.render(), view=self.card)


class ResultsView(SafeView):
    show_closed = False

    def __init__(self, bot, user_id):
        super().__init__(bot, user_id)
        self.page = 0

    def page_controls(self, total, *, row=1):
        for label, step in [("‹", -1), ("›", 1)]:
            button = discord.ui.Button(
                label=label, row=row, disabled=not 0 <= self.page + step < total
            )

            async def turn(interaction, offset=step):
                await interaction.response.defer()
                self.page += offset
                await interaction.edit_original_response(embed=await self.render(), view=self)

            button.callback = turn
            self.add_item(button)


class TaskNeighbors(ResultsView):
    def __init__(self, card):
        super().__init__(card.bot, card.user_id)
        self.card = card

    async def render(self):
        task = await self.card.load_task()
        neighbors = await self.bot.planner.task_neighbors(task)
        total = max(1, (len(neighbors) + 24) // 25)
        self.page = min(self.page, total - 1)
        shown = neighbors[self.page * 25 : self.page * 25 + 25]
        self.clear_items()
        if shown:
            picker = SearchableSelect(
                placeholder="Перейти к задаче",
                options=[
                    discord.SelectOption(
                        label=task_code(r, task["side"]),
                        value=str(r["id"]),
                        description=r["relation"],
                    )
                    for r in shown
                ],
            )

            async def go(i):
                await replace_view(i, TaskSettings(self.bot, self.user_id, int(picker.values[0])))

            picker.callback = go
            self.add_item(picker)
        if total > 1:
            self.page_controls(total)
        add_back_button(self, self.card, label="Назад", row=2)
        return discord.Embed(
            title=f"Связи · {task_code(task, task['side'])}",
            color=0xA878FF,
            description="Выбери задачу для перехода." if shown else "Нет действующих связей.",
        )


class EventsView(ResultsView):
    def __init__(self, bot, user_id, query, *, group=None, return_to=None, kind=None):
        super().__init__(bot, user_id)
        self.group_filter = self.state_filter = self.assignee_filter = None
        self.sort = "date"
        self.query = query
        self.kind = kind or ("meet" if group and group.get("side") == "ADM" else "event")
        self.assignee_role = False
        self.group = group
        self.return_to = return_to

    async def render(self):
        if self.group is None:
            rows = await matching_events(self.bot, self.query, kind=self.kind, include_done=True)
        else:
            current = await self.bot.planner.group_by_id(self.group["id"])
            if current is None:
                self.clear_items()
                if self.return_to is not None:
                    add_back_button(self, self.return_to, label="Назад", row=1)
                return discord.Embed(title="Группа удалена", color=0xA878FF)
            self.group = current
            rows = await self.bot.planner.all_events(group_id=self.group["id"])
        from .workspace import add_closed_toggle, filter_rows

        rows = [r for r in rows if entry_kind(r) == self.kind]
        for row in rows:
            row["group_ids"] = json.loads(row["group_ids"])
            row["display_state"] = event_stage(row["state"])
        if self.assignee_filter:
            if self.assignee_role:
                rows = [r for r in rows if self.assignee_filter in role_ids(r)]
            else:
                from .domain import member_roles

                roles = set(await member_roles(self.bot, self.assignee_filter))
                rows = [
                    r
                    for r in rows
                    if self.assignee_filter in assignee_ids(r)
                    or roles.intersection(role_ids(r))
                    or self.assignee_filter == r["lead_id"]
                    or self.kind == "meet"
                    and r["lead_id"] is None
                    and self.assignee_filter == r["creator_id"]
                ]
        rows = filter_rows(rows, self)
        embed, self.page, total = calendar_embed(
            rows, self.bot.config.timezone, private=True, page=self.page
        )
        names = {"event": "События", "meet": "Миты", "project": "Проекты"}
        embed.title = names[self.kind] + (f" · {self.group['name']}" if self.group else "")
        if not rows:
            embed.description = "По выбранным условиям записей нет."
        self.clear_items()
        add_closed_toggle(self, row=1)
        add_event_picker(self, rows, in_place=True)
        self.page_controls(total)
        if self.return_to is not None:
            add_back_button(self, self.return_to, label="Назад", row=1)
        create = discord.ui.Button(
            label={"project": "Создать проект", "meet": "Создать мит", "event": "Создать событие"}[
                self.kind
            ],
            row=2,
            style=discord.ButtonStyle.primary,
        )

        async def open_form(i):
            if self.group is None:
                await replace_view(
                    i, GroupsView(self.bot, self.user_id, return_to=self, kind=self.kind)
                )
            else:
                form = ProjectModal(self) if self.kind == "project" else EventCreateModal(self)
                await i.response.send_modal(form)

        create.callback = open_form
        if self.kind == "meet":
            side = self.group["side"] if self.group else "ADM"
            create.label = f"Создать мит · {side}"
            create.emoji = "🔒" if side == "ADM" else "👥"
        self.add_item(create)
        if self.kind == "meet" and self.group is None:
            mem = discord.ui.Button(
                label="Создать мит · MEM", emoji="👥", row=2, style=discord.ButtonStyle.success
            )

            async def mem_groups(i):
                await replace_view(
                    i,
                    GroupsView(
                        self.bot, self.user_id, return_to=self, kind="meet", meet_side="MEM"
                    ),
                )

            mem.callback = mem_groups
            self.add_item(mem)
        if self.group is not None:
            reminders = discord.ui.Button(label="Напоминания задач", row=2)

            async def set_reminders(i):
                from .task_reminders import ReminderForm

                require_organizer(self.bot, i, user_id=self.user_id)
                await i.response.send_modal(await ReminderForm.for_group(self, self.group["id"]))

            reminders.callback = set_reminders
            self.add_item(reminders)
            if self.group["side"] in ("ADM", "MEM"):
                other = (
                    "meet"
                    if self.kind != "meet"
                    else ("project" if self.group["side"] == "ADM" else "event")
                )
                switch = discord.ui.Button(label=names[other], row=2)

                async def switch_kind(i):
                    await replace_view(
                        i,
                        EventsView(
                            self.bot,
                            self.user_id,
                            "",
                            group=self.group,
                            return_to=self.return_to,
                            kind=other,
                        ),
                    )

                switch.callback = switch_kind
                self.add_item(switch)
        filters = discord.ui.Button(label="Фильтры", row=2)

        async def change_filters(i):
            from .workspace import open_filters

            require_organizer(self.bot, i, user_id=self.user_id)
            await open_filters(i, self)

        filters.callback = change_filters
        self.add_item(filters)
        return embed


class ProjectModal(discord.ui.Modal, title="Создать проект"):
    name = discord.ui.TextInput(label="Название проекта", max_length=120)
    description = discord.ui.TextInput(
        label="Цель проекта", max_length=1000, style=discord.TextStyle.paragraph
    )

    def __init__(self, view):
        super().__init__(timeout=600)
        self.view = view

    async def on_submit(self, interaction):
        v = self.view
        require_organizer(v.bot, interaction, user_id=v.user_id)
        await interaction.response.defer()
        eid = await v.bot.planner.create_event(
            str(self.name),
            None,
            None,
            None,
            v.user_id,
            v.user_id,
            description=str(self.description),
            group_id=v.group["id"],
            project=True,
        )
        card = TaskView(v.bot, v.user_id, eid, return_to=v, tasks_only=True)
        await interaction.edit_original_response(embed=await card.render(), view=card)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class EventCreateModal(discord.ui.Modal, title="Создать событие"):
    def __init__(self, view):
        super().__init__(timeout=600)
        self.view = view
        if view.kind == "meet":
            self.title = f"Создать мит · {view.group['side']}"
        self.fields = {}
        for key, label, limit, required, placeholder in (
            ("title", "Название", EVENT_TITLE_LIMIT, True, "Например, встреча команды"),
            (
                "description",
                "Описание",
                EVENT_DESCRIPTION_LIMIT,
                True,
                "Тема, программа или цель",
            ),
            ("starts", "Начало", 40, False, "Например, 20.4 19:00"),
            ("deadline", "Дедлайн", 40, False, "Дата или дата и время"),
            ("reminders", "Напоминания до старта", 240, False, EXAMPLE),
        ):
            field = discord.ui.TextInput(
                required=required,
                max_length=limit,
                placeholder=placeholder,
                style=discord.TextStyle.paragraph
                if key == "description"
                else discord.TextStyle.short,
            )
            self.fields[key] = field
            self.add_item(discord.ui.Label(text=label, component=field))

    async def on_submit(self, interaction):
        view = self.view
        require_organizer(view.bot, interaction, user_id=view.user_id)
        values = {key: str(field) for key, field in self.fields.items()}
        tz = view.bot.config.timezone
        start = parse_event_datetime(values["starts"], tz)
        await interaction.response.defer()
        event_id = await view.bot.planner.create_event(
            values["title"],
            start,
            None,
            None,
            view.user_id,
            view.user_id,
            deadline=parse_deadline(values["deadline"], tz),
            description=values["description"],
            group_id=view.group["id"],
            mem_meeting=view.kind == "meet" and view.group["side"] == "MEM",
            reminder_offsets=event_offsets(values["reminders"]),
        )
        card = TaskView(view.bot, view.user_id, event_id, return_to=view)
        await interaction.edit_original_response(embed=await card.render(), view=card)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class GroupsView(ResultsView):
    def __init__(self, bot, user_id, *, return_to=None, kind=None, meet_side="ADM"):
        self.meet_side = meet_side
        super().__init__(bot, user_id)
        self.return_to = return_to
        self.kind = kind

    async def render(self):
        groups = await self.bot.planner.groups(
            side=self.meet_side
            if self.kind == "meet"
            else {"event": "MEM", "project": "ADM"}.get(self.kind)
        )
        total = max(1, (len(groups) + PAGE_SIZE - 1) // PAGE_SIZE)
        self.page = min(max(self.page, 0), total - 1)
        shown = groups[self.page * PAGE_SIZE : (self.page + 1) * PAGE_SIZE]
        embed = discord.Embed(
            title=f"Группа для создания {ENTRY_GENITIVE[self.kind]}" if self.kind else "Группы",
            description="\n".join(
                f"**#{row['id']} {escaped(row['name'])}** · {row['side']} "
                f"· карточек {row['event_count']}"
                for row in shown
            ),
            color=0xA878FF,
        )
        if self.kind == "meet":
            embed.title += f" · {self.meet_side}"
            if not shown:
                embed.description = f"Сначала создай группу {self.meet_side} через /с группы."
        self.clear_items()
        if shown:
            options = [
                discord.SelectOption(label=f"#{r['id']} · {r['name']}"[:100], value=str(r["id"]))
                for r in groups
            ]
            first = self.page * PAGE_SIZE
            menu = SearchableSelect(
                placeholder="Открыть группу",
                row=0,
                options=options[first : first + PAGE_SIZE],
                search_options=options,
            )
            choices = {str(row["id"]): row for row in groups}

            async def choose(interaction, value):
                view = EventsView(
                    self.bot,
                    self.user_id,
                    "",
                    group=choices[value],
                    return_to=self,
                    kind=self.kind,
                )
                if self.kind:
                    form = ProjectModal(view) if self.kind == "project" else EventCreateModal(view)
                    await interaction.response.send_modal(form)
                    return
                await replace_view(interaction, view)

            menu.navigate(choose)
            self.add_item(menu)
        if total > 1:
            self.page_controls(total)
            embed.set_footer(text=f"{self.page + 1}/{total}")
        if self.return_to is not None:
            add_back_button(self, self.return_to, label="Назад", row=1)
        return embed


class EventGroupsView(ResultsView):
    def __init__(self, card):
        super().__init__(card.bot, card.user_id)
        self.card = card
        self.changes = {}

    async def render(self):
        event = await self.bot.planner.event(self.card.event_id)
        if not event:
            raise UserError("Событие удалено.")
        catalogue = await self.bot.planner.groups(side=event["side"])
        current = await self.bot.planner.event_group_ids(self.card.event_id)
        selected = {
            row["id"] for row in catalogue if self.changes.get(row["id"], row["id"] in current)
        }
        names = ", ".join(escaped(row["name"]) for row in catalogue if row["id"] in selected)
        embed = discord.Embed(
            title=f"Группы {ENTRY_GENITIVE[entry_kind(event)]} #{self.card.event_id}",
            description=(names[:1500] or "Без группы"),
            color=0xA878FF,
        )
        total = max(1, (len(catalogue) + PAGE_SIZE - 1) // PAGE_SIZE)
        self.page = min(max(0, self.page), total - 1)
        shown = catalogue[self.page * PAGE_SIZE : (self.page + 1) * PAGE_SIZE]
        self.clear_items()
        if shown:
            menu = SearchableSelect(
                placeholder="Отметь нужные группы на этой странице",
                row=0,
                min_values=0,
                max_values=len(shown),
                options=[
                    discord.SelectOption(
                        label=row["name"][:100],
                        value=str(row["id"]),
                        default=row["id"] in selected,
                    )
                    for row in shown
                ],
            )

            async def choose(interaction):
                chosen = set(map(int, menu.values))
                visible = {row["id"] for row in shown}
                for group_id in (selected & visible) ^ chosen:
                    included = group_id in chosen
                    if included == (group_id in current):
                        self.changes.pop(group_id, None)
                    else:
                        self.changes[group_id] = included
                await replace_view(interaction, self)

            menu.callback = choose
            self.add_item(menu)
        if total > 1:
            self.page_controls(total)
            embed.set_footer(text=f"{self.page + 1}/{total}")
        save = discord.ui.Button(
            label="Сохранить", row=1, disabled=not self.changes, style=discord.ButtonStyle.primary
        )

        async def apply(interaction):
            await interaction.response.defer()
            await self.bot.planner.change_event_groups(
                self.card.event_id,
                self.user_id,
                add=[group_id for group_id, included in self.changes.items() if included],
                remove=[group_id for group_id, included in self.changes.items() if not included],
            )
            self.changes.clear()
            await interaction.edit_original_response(embed=await self.card.render(), view=self.card)

        save.callback = apply
        self.add_item(save)
        add_back_button(self, self.card, label="Назад", row=1)
        return embed


def event_number(query):
    digits = query.removeprefix("#")
    if digits.isascii() and digits.isdecimal() and len(digits) <= 18:
        return int(digits)
    return None


async def matching_events(bot, query, *, kind=None, include_done=False):
    from .domain import task_code

    rows = await bot.planner.all_events()
    value = query.strip().casefold()
    number = event_number(value)
    matches = [
        row
        for row in rows
        if (not kind or entry_kind(row) == kind)
        and (include_done or row["state"] not in ("done", "canceled"))
        and (
            value in row["title"].casefold()
            or row["id"] == number
            or value in task_code(row, row["side"]).casefold()
        )
    ]

    if kind and value:
        exact = [
            r for r in matches if r["id"] == number or task_code(r, r["side"]).casefold() == value
        ]
        return exact or matches
    return matches


async def send_event_list(bot, interaction, query="", *, kind="event"):
    require_organizer(bot, interaction)
    view = EventsView(bot, interaction.user.id, query, kind=kind)
    if query.strip():
        rows = await matching_events(bot, query, kind=kind)
        if len(rows) == 1:
            view = TaskView(
                bot,
                interaction.user.id,
                rows[0]["id"],
                tasks_only=kind == "project",
                return_to=EventsView(bot, interaction.user.id, "", kind=kind),
            )
    from .live_tasks import track_panel

    message = await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)
    track_panel(view, message)


AUDIT_ACTIONS = {
    "event.create": "Создано событие",
    "event.edit": "Изменено событие",
    "event.archive": "Событие убрано в архив",
    "event.restore": "Событие восстановлено",
    "event.reopen": "Возобновлена подготовка",
    "event.announce": "Опубликован анонс в Discord",
    "event.groups": "Изменены группы события",
    "event.cancel": "Событие отменено",
    "task.create": "Добавлена задача",
    "task.edit": "Изменена задача",
    "task.move": "Перенос задачи",
    "task.block": "Проблема с задачей",
    "task.archive": "Удалены задачи",
    "task.reminders": "Изменены напоминания задачи",
    "note": "Заметка",
    "note.delete": "Заметка удалена",
    "discord.import": "Добавлено событие Discord",
    "discord.update": "Обновлено событие Discord",
    "discord.unavailable": "Событие завершено или удалено в Discord",
}
AUDIT_FIELDS = {
    "title": "Название",
    "description": "Описание",
    "group_name": "Группа",
    "groups": "Группы",
    "starts": "Начало",
    "ends": "Конец",
    "state": "Статус",
    "status": "Статус Discord",
    "owner_id": "Ответственный",
    "owner": "Ответственный",
    "assignees": "Ответственные",
    "tags": "Кого отметили",
    "parent": "Родительская задача",
    "parent_id": "Родительская задача",
    "depends_on": "Зависит от",
    "task": "Задача",
    "tasks": "Задачи",
    "problem": "Проблема",
    "deadline": "Дедлайн",
    "reason": "Причина",
    "id": "ID Discord",
    "previous_discord_id": "ID отменённого события Discord",
    "open_end": "Окончание не задано",
    "reminder": "Напоминания",
    "note_id": "Номер заметки",
}


def audit_value(key, value):
    if value is None:
        return "не задано"
    if key == "groups":
        return ", ".join(escaped(name) for name in value) or "Без группы"
    if key in ("starts", "ends", "deadline"):
        return f"<t:{value}:f>"
    if key in ("owner", "owner_id"):
        return f"<@{value}>"
    if key in ("assignees", "tags"):
        return user_tags(value) or "пока никто"
    if key == "task":
        return f"#{value}"
    if key == "state":
        return EVENT_STATES.get(
            value,
            TASK_STATE_LABELS.get(value, value),
        )
    return escaped(value)


def audit_body(detail):
    lines = []
    if "text" in detail:
        if "task" in detail:
            label = f"**Задача #{detail['task']}**"
            if detail.get("task_title"):
                label += f" · {escaped(detail['task_title'])}"
            lines.append(label)
        lines.append(escaped(detail["text"]))
        if detail.get("tags"):
            lines.append(f"**Кого отметили** · {user_tags(detail['tags'])}")
        return "\n\n".join(lines)
    for key, value in detail.items():
        if isinstance(value, dict) and "was" in value:
            text = f"{audit_value(key, value['was'])} → {audit_value(key, value['now'])}"
        else:
            text = audit_value(key, value)
        lines.append(f"**{AUDIT_FIELDS.get(key, key)}:** {text}")
    return "\n".join(lines) or "Без дополнительных данных."


class AuditView(ResultsView):
    def __init__(self, bot, user_id, event_id, *, task_id=None, selected_filter="all"):
        super().__init__(bot, user_id)
        self.event_id = event_id
        self.task_id = task_id
        self.filter = selected_filter

    async def render(self):
        where = "event_id=?"
        params = [self.event_id]
        if self.task_id is not None:
            where += " AND task_id=?"
            params.append(self.task_id)
        if self.filter == "notes":
            where += " AND action='note'"
        elif self.filter == "problems":
            where += " AND action='task.block'"
        count = await self.bot.db.one(f"SELECT count(*) AS n FROM audit WHERE {where}", params)
        total = count["n"]
        self.page = min(max(self.page, 0), max(0, total - 1))
        row = await self.bot.db.one(
            f"SELECT * FROM audit WHERE {where} ORDER BY id DESC LIMIT 1 OFFSET ?",
            (*params, self.page),
        )
        container = "карточки"
        if self.task_id is None:
            event = await self.bot.planner.event(self.event_id)
            if event:
                container = ENTRY_GENITIVE[entry_kind(event)]
        embed = discord.Embed(
            title=(
                f"Заметки задачи #{self.task_id}"
                if self.task_id is not None
                else f"Заметки {container} #{self.event_id}"
            ),
            description="Тут пока пусто.",
            color=0xA878FF,
        )
        if row:
            author = f"<@{row['actor_id']}>" if row["actor_id"] else "Discord / бот"
            detail = json.loads(row["detail"])
            text = audit_body(detail)
            action = AUDIT_ACTIONS.get(row["action"], row["action"])
            if row["action"] == "note":
                action += f" #{row['id']}"
                publication = {
                    "local": "В карточке",
                    "posted": "Отправлена в канал",
                    "pending": "Доставка в канал не подтверждена",
                }.get(detail.get("publication"), "Старая запись без отметки об отправке")
                text = f"**{publication}**\n\n{text}"
            embed.title += f" · {action}"
            embed.description = f"{author} · <t:{row['created']}:f>\n\n{text}"[:4096]
            embed.set_footer(text=f"{self.page + 1}/{max(1, total)}")
        self.clear_items()
        select = SearchableSelect(
            placeholder="Что показать?",
            row=0,
            options=[
                discord.SelectOption(label=label, value=key, default=key == self.filter)
                for key, label in (
                    ("all", "Заметки и проблемы"),
                    ("problems", "Проблемы"),
                )
            ],
        )

        async def choose(interaction):
            await interaction.response.defer()
            self.filter, self.page = select.values[0], 0
            await interaction.edit_original_response(embed=await self.render(), view=self)

        select.callback = choose
        self.add_item(select)
        self.page_controls(max(1, total))
        return embed
