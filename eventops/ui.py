import logging
from datetime import datetime

import discord

from .domain import EVENT_STATES, TASK_STATES, UserError, date_range

log = logging.getLogger(__name__)
PAGE_SIZE = 8


def escaped(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(text)))


def organizer(bot, interaction):
    member = interaction.user
    return (
        interaction.guild_id == bot.config.guild_id
        and isinstance(member, discord.Member)
        and (
            member.guild_permissions.administrator
            or any(r.id == bot.config.organizer_role_id for r in member.roles)
        )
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


def interval(row, tz):
    start = datetime.fromtimestamp(row["starts"], tz).strftime("%d.%m.%Y %H:%M")
    if row.get("open_end"):
        return start + " → окончание не задано"
    end = datetime.fromtimestamp(row["ends"], tz).strftime("%d.%m.%Y %H:%M")
    return start + " — " + end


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
    period = ""
    if starts is not None and ends is not None:
        period = (
            datetime.fromtimestamp(starts, tz).strftime("%d.%m.%Y %H:%M")
            + " → "
            + datetime.fromtimestamp(ends, tz).strftime("%d.%m.%Y %H:%M")
            + " · "
        )
    embed.set_footer(text=f"{period}{tz.key} · {page + 1}/{total} · всего {len(rows)}")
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
    def __init__(self, bot, user_id, title, label, callback, *, long=False, limit=1500):
        super().__init__(title=title[:45])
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
            await interaction.response.defer(ephemeral=True)
            result = await self.handler(str(self.value), interaction.user.id)
            self.bot.dirty = True
            await interaction.followup.send(result or "Сохранено. Обнови чек-лист.", ephemeral=True)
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
            problem = "\n⛔ " + escaped(row["problem"]) if row["problem"] else ""
            embed.add_field(
                name=f"{TASK_STATES[row['state']]} #{row['id']} · {row['title']}"[:256],
                value=f"{parent}{owner}{dependency}{problem}"[:1024],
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
        label="Мой календарь", style=discord.ButtonStyle.primary, custom_id="eventops:calendar:v1"
    )
    async def calendar(self, interaction, button):
        if interaction.guild_id != self.bot.config.guild_id:
            return
        await interaction.response.defer(ephemeral=True)
        row = await self.bot.db.one(
            "SELECT * FROM panels WHERE message_id=?", (interaction.message.id,)
        )
        if not row:
            raise UserError("Плашка удалена из списка. Вызови /календарь показать.")
        start, end = (row["starts"], row["ends"])
        if start is None:
            start, end = date_range(None, None, self.bot.config.timezone)
        await send_calendar(self.bot, interaction, start, end)

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)
