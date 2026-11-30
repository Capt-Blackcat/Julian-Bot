import calendar
import logging
from datetime import datetime, timedelta

import discord

from .domain import EVENT_STATES, TASK_STATES, UserError, date_range, parse_time

log = logging.getLogger(__name__)
PAGE_SIZE = 8


def escaped(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(text)))


def organizer(bot, interaction):
    member = interaction.user
    return (
        interaction.guild_id == bot.config.guild_id
        and bot.config.organizer_role_id != interaction.guild_id
        and isinstance(member, discord.Member)
        and any(r.id == bot.config.organizer_role_id for r in member.roles)
    )


def require_organizer(bot, interaction):
    if not organizer(bot, interaction):
        raise UserError("Нужна роль организатора.")


async def error_reply(interaction, error):
    if isinstance(error, UserError):
        message = str(error)
    else:
        log.error("Discord interaction failed", exc_info=(type(error), error, error.__traceback__))
        message = "Не удалось выполнить действие. Проверь /сервис статус или журнал процесса бота."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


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


def interval(row, tz):
    start = stamp(row["starts"], tz)
    if row.get("open_end"):
        return start
    return start + " → " + stamp(row["ends"], tz)


def calendar_embed(rows, tz, *, private, page=0, starts=None, ends=None):
    total = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), total - 1)
    selected = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    lines = []
    for row in selected:
        dates = interval(row, tz)
        if private:
            owner = f"<@{row['owner_id']}>" if row["owner_id"] else "не назначен"
            lines.append(
                f"**#{row['id']} · {escaped(row['title'])}**\n"
                f"{dates}\n{escaped(row['group_name'])} · {EVENT_STATES[row['state']]}"
                f" · {owner}"
            )
        else:
            # Deliberately never interpolate title, group, owner, Discord URL or IDs here.
            lines.append(f"**Событие**\n{dates}")
    embed = discord.Embed(
        title="Календарь организатора" if private else "Календарь событий",
        description="\n\n".join(lines) or "В этом диапазоне событий нет.",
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
                raise UserError("Открой собственную плашку через команду.")
            if self.private:
                require_organizer(self.bot, interaction)
            return True
        except UserError as exc:
            await error_reply(interaction, exc)
            return False

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)


class InputModal(discord.ui.Modal):
    def __init__(
        self, bot, user_id, title, label, callback, *, long=False, limit=1500, refresh=None
    ):
        super().__init__(title=title[:45])
        self.refresh = refresh
        self.bot, self.user_id, self.handler = bot, user_id, callback
        self.value = discord.ui.TextInput(
            label=label[:45],
            max_length=limit,
            style=discord.TextStyle.paragraph if long else discord.TextStyle.short,
        )
        self.add_item(self.value)

    async def on_submit(self, interaction):
        try:
            require_organizer(self.bot, interaction)
            if interaction.user.id != self.user_id:
                raise UserError("Эта форма открыта другим пользователем.")
            await interaction.response.defer(ephemeral=True, thinking=not self.refresh)
            result = await self.handler(str(self.value), interaction.user.id)
            self.bot.dirty = True
            if self.refresh:
                await interaction.edit_original_response(
                    embed=await self.refresh.render(), view=self.refresh
                )
            await interaction.followup.send(result or "Сохранено.", ephemeral=True)
        except Exception as exc:
            await error_reply(interaction, exc)

    async def on_error(self, interaction, error):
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
            self.starts, self.ends, private=self.private, group=self.group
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
            select = discord.ui.Select(
                placeholder="Событие → чек-лист",
                row=0,
                options=[
                    discord.SelectOption(label=f"#{r['id']} {r['title']}"[:100], value=str(r["id"]))
                    for r in selected
                ],
            )

            async def choose(interaction):
                await interaction.response.defer(ephemeral=True)
                await send_tasks(self.bot, interaction, int(select.values[0]))

            select.callback = choose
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


def ordered_tasks(rows):
    children = {}
    for row in rows:
        children.setdefault(row["parent_id"], []).append(row)
    result = []

    def visit(parent, depth):
        for row in children.get(parent, []):
            result.append((row, depth))
            visit(row["id"], depth + 1)

    visit(None, 0)
    return result


class TaskView(SafeView):
    def __init__(self, bot, user_id, event_id):
        super().__init__(bot, user_id)
        self.event_id = event_id
        self.page = 0
        self.selected = None
        self.rows = []

    async def render(self):
        event = await self.bot.db.one(
            "SELECT * FROM events WHERE id=? AND archived=0", (self.event_id,)
        )
        if not event:
            raise UserError("Событие архивировано.")
        self.rows = await self.bot.planner.tasks(self.event_id)
        ordered = ordered_tasks(self.rows)
        total = max(1, (len(ordered) + 5) // 6)
        self.page = min(max(self.page, 0), total - 1)
        page_rows = ordered[self.page * 6 : (self.page + 1) * 6]
        if self.selected not in {r["id"] for r, _ in page_rows}:
            self.selected = page_rows[0][0]["id"] if page_rows else None
        embed = discord.Embed(title=f"#{event['id']} · {event['title']}"[:256], color=0xA878FF)
        done = sum(r["state"] == "done" for r in self.rows)
        blocked = sum(r["state"] == "blocked" for r in self.rows)
        embed.description = (
            f"{escaped(event['group_name'])} · {EVENT_STATES[event['state']]}\n"
            f"{interval(event, self.bot.config.timezone)}\n"
            f"✅ {done}/{len(self.rows)} · ⛔ {blocked}"
        )
        if not page_rows:
            embed.add_field(name="Чек-лист пуст", value="Добавь первую задачу кнопкой ниже.")
        for row, depth in page_rows:
            owner = f"<@{row['owner_id']}>" if row["owner_id"] else "ответственный не назначен"
            dependency = f" · зависит от #{row['depends_on']}" if row["depends_on"] else ""
            parent = f"↳ #{row['parent_id']} · " if depth else ""
            deadline = (
                " · до " + stamp(row["deadline"], self.bot.config.timezone)
                if row.get("deadline") is not None
                else ""
            )
            problem = "\n⛔ " + escaped(row["problem"]) if row["problem"] else ""
            embed.add_field(
                name=f"{TASK_STATES[row['state']]} #{row['id']} · {row['title']}"[:256],
                value=f"{parent}{owner}{deadline}{dependency}{problem}"[:850],
                inline=False,
            )
        embed.set_footer(text=f"{self.page + 1}/{total} · действия относятся к выбранной задаче")
        self.clear_items()
        if page_rows:
            select = discord.ui.Select(
                placeholder="Выбери задачу",
                row=0,
                options=[
                    discord.SelectOption(
                        label=f"#{r['id']} {r['title']}"[:100],
                        value=str(r["id"]),
                        default=r["id"] == self.selected,
                    )
                    for r, _ in page_rows
                ],
            )

            async def choose(interaction):
                self.selected = int(select.values[0])
                await interaction.response.edit_message(embed=await self.render(), view=self)

            select.callback = choose
            self.add_item(select)
        for label, state in [
            ("В работу", "doing"),
            ("Готово", "done"),
            ("Открыть", "todo"),
            ("Проблема", "blocked"),
        ]:
            button = discord.ui.Button(
                label=label,
                row=1,
                disabled=self.selected is None,
                style=discord.ButtonStyle.success
                if state == "done"
                else discord.ButtonStyle.secondary,
            )

            async def status(interaction, new_state=state):
                task_id = self.selected
                if new_state == "blocked":

                    async def save(text, actor):
                        await self.bot.planner.change_task(
                            task_id, actor, state="blocked", problem=text
                        )

                    await interaction.response.send_modal(
                        InputModal(
                            self.bot,
                            interaction.user.id,
                            "Что блокирует задачу?",
                            "Причина и что нужно",
                            save,
                            long=True,
                            limit=800,
                        )
                    )
                else:
                    await interaction.response.defer()
                    await self.bot.planner.change_task(
                        task_id, interaction.user.id, state=new_state
                    )
                    self.bot.dirty = True
                    await interaction.edit_original_response(embed=await self.render(), view=self)

            button.callback = status
            self.add_item(button)
        for label, action in [
            ("Добавить задачу", "root"),
            ("Подзадача", "child"),
            ("Заметка", "note"),
        ]:
            button = discord.ui.Button(
                label=label, row=2, disabled=action == "child" and self.selected is None
            )

            async def add(interaction, kind=action):
                parent = self.selected if kind == "child" else None

                async def save(text, actor):
                    if kind == "note":
                        await self.bot.planner.note(self.event_id, actor, text)
                    else:
                        task_id = await self.bot.planner.add_task(
                            self.event_id, text, actor, parent, None, actor
                        )
                        return (
                            f"Добавлена задача #{task_id}. Ответственный — ты. "
                            "Изменить: /задача назначить."
                        )

                await interaction.response.send_modal(
                    InputModal(
                        self.bot,
                        interaction.user.id,
                        "Заметка" if kind == "note" else "Новая задача",
                        "Текст" if kind == "note" else "Что нужно сделать",
                        save,
                        long=kind == "note",
                        limit=1500 if kind == "note" else 160,
                        refresh=self,
                    )
                )

            button.callback = add
            self.add_item(button)
        for label, delta in [("←", -1), ("Обновить", 0), ("→", 1)]:
            button = discord.ui.Button(
                label=label,
                row=3,
                disabled=(delta == -1 and self.page == 0)
                or (delta == 1 and self.page + 1 >= total),
            )

            async def turn(interaction, step=delta):
                await interaction.response.defer()
                self.page += step
                await interaction.edit_original_response(embed=await self.render(), view=self)

            button.callback = turn
            self.add_item(button)
        settings = discord.ui.Button(
            label="Настроить задачу", row=4, disabled=self.selected is None
        )

        async def configure(interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            view = TaskSettings(self.bot, interaction.user.id, self.selected)
            await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

        settings.callback = configure
        self.add_item(settings)
        return embed


async def send_tasks(bot, interaction, event_id):
    require_organizer(bot, interaction)
    view = TaskView(bot, interaction.user.id, event_id)
    await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)


class PublicPanel(discord.ui.View):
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
        await interaction.response.defer(ephemeral=True)
        row = await self.bot.db.one(
            "SELECT * FROM panels WHERE message_id=?", (interaction.message.id,)
        )
        if not row:
            raise UserError("Плашка удалена из списка. Вызови /календарь показать.")
        await send_month(self.bot, interaction)

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)


class MonthView(SafeView):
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
        rows = await self.bot.planner.list_events(a, b, private=True)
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
        embed.title = f"📅 {names.split()[first.month - 1]}"
        embed.description = (
            "```\n" + "\n".join(grid) + "\n```\n* — есть события\n\n" + embed.description
        )
        self.clear_items()
        add_event_picker(self, rows[self.page * PAGE_SIZE : (self.page + 1) * PAGE_SIZE])
        for label, months, pages in [
            ("‹ Месяц", -1, 0),
            ("Месяц ›", 1, 0),
            ("‹ События", 0, -1),
            ("События ›", 0, 1),
        ]:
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
        return embed


def add_event_picker(view, rows):
    if not rows:
        return
    select = discord.ui.Select(
        placeholder="Открыть событие",
        row=0,
        options=[
            discord.SelectOption(
                label=r["title"][:100],
                value=str(r["id"]),
                description=f"#{r['id']} · {stamp(r['starts'], view.bot.config.timezone)}",
            )
            for r in rows
        ],
    )

    async def choose(interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await send_tasks(view.bot, interaction, int(select.values[0]))

    select.callback = choose
    view.add_item(select)


async def send_month(bot, interaction):
    require_organizer(bot, interaction)
    view = MonthView(bot, interaction.user.id)
    await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)


class TaskSettings(SafeView):
    def __init__(self, bot, user_id, task_id):
        super().__init__(bot, user_id)
        self.task_id = task_id
        self.channel_id = None

    async def render(self):
        task = await self.bot.db.one(
            "SELECT t.* FROM tasks t JOIN events e ON e.id=t.event_id "
            "WHERE t.id=? AND t.archived=0 AND e.archived=0",
            (self.task_id,),
        )
        if not task:
            raise UserError("Задача больше недоступна.")
        owner = f"<@{task['owner_id']}>" if task["owner_id"] else "Не назначен"
        deadline = (
            stamp(task["deadline"], self.bot.config.timezone)
            if task["deadline"] is not None
            else "Не задан"
        )
        return discord.Embed(
            title=f"⚙ {task['title']}",
            description=(
                f"Ответственный · {owner}\nДедлайн · {deadline}\n"
                + (f"Канал для уведомления · <#{self.channel_id}>" if self.channel_id else "")
            ),
            color=0xA878FF,
        )

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Назначить ответственного", row=0)
    async def owner(self, interaction, select):
        await interaction.response.defer()
        member = select.values[0]
        if not isinstance(member, discord.Member) or member.bot:
            raise UserError("Выбери участника сервера.")
        await self.bot.planner.change_task(self.task_id, interaction.user.id, owner=member.id)
        await interaction.edit_original_response(embed=await self.render(), view=self)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder="Канал для уведомления",
        row=1,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
    )
    async def channel(self, interaction, select):
        self.channel_id = select.values[0].id
        await interaction.response.edit_message(embed=await self.render(), view=self)

    @discord.ui.button(label="Дедлайн", row=2)
    async def deadline(self, interaction, button):
        async def save(value, actor):
            tz = self.bot.config.timezone
            date, _, clock = value.strip().partition(" ")
            deadline = None
            if value.strip() != "-":
                day = local_date(date, tz)
                deadline = parse_time(f"{day} {clock or '23:59'}", tz)
            await self.bot.planner.change_task(self.task_id, actor, deadline=deadline)
            return "Дедлайн сохранён."

        await interaction.response.send_modal(
            InputModal(
                self.bot,
                self.user_id,
                "Дедлайн задачи",
                "20.4 19:00 или - для сброса",
                save,
                limit=20,
                refresh=self,
            )
        )

    @discord.ui.button(label="Отправить с тегом", row=2)
    async def notify(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = interaction.guild.get_channel(self.channel_id) if self.channel_id else None
        if not channel:
            raise UserError("Сначала выбери канал.")
        permissions = channel.permissions_for(interaction.user)
        if not permissions.view_channel or not permissions.send_messages:
            raise UserError("У тебя нет права писать в этот канал.")
        task = await self.bot.db.one(
            "SELECT t.*,e.title AS event_title FROM tasks t JOIN events e ON e.id=t.event_id "
            "WHERE t.id=? AND t.archived=0 AND e.archived=0",
            (self.task_id,),
        )
        if not task or not task["owner_id"]:
            raise UserError("Сначала назначь ответственного.")
        member = interaction.guild.get_member(task["owner_id"])
        if not member or not channel.permissions_for(member).view_channel:
            raise UserError("Ответственный должен иметь доступ к каналу.")
        deadline = (
            stamp(task["deadline"], self.bot.config.timezone)
            if task["deadline"] is not None
            else "не задан"
        )
        await channel.send(
            f"{member.mention} · **{escaped(task['event_title'])}**\n"
            f"{escaped(task['title'])}\nДедлайн · {deadline}",
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member]),
        )
        await interaction.followup.send("Уведомление отправлено.", ephemeral=True)
