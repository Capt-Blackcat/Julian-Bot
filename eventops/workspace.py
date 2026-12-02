"""Фильтры списков событий и личная панель /я."""

import discord

from .domain import EVENT_SIDE, EVENT_STATES, TASK_STATE_LABELS, UserError, task_stage
from .task_dm import MemberTask
from .ui import (
    ResultsView,
    TaskSettings,
    TaskView,
    error_reply,
    organizer,
    replace_view,
    require_organizer,
)


class ListFilter(discord.ui.Modal, title="Фильтры"):
    def __init__(self, view, *, personal=False):
        super().__init__(timeout=600)
        self.view, self.personal = view, personal
        self.group = discord.ui.TextInput(
            required=False, max_length=19, default=str(view.group_filter or "")
        )
        self.add_item(discord.ui.Label(text="ID группы", component=self.group))
        self.state = discord.ui.Select(
            min_values=0,
            required=False,
            options=[
                discord.SelectOption(label=v, value=k, default=k == view.state_filter)
                for k, v in {
                    "draft": "Черновик",
                    "planning": "В процессе",
                    "ready": "Готово",
                    "done": "Завершено",
                    "canceled": "Отменено",
                }.items()
            ],
        )
        self.add_item(discord.ui.Label(text="Статус", component=self.state))
        self.sort = discord.ui.Select(
            options=[
                discord.SelectOption(label=v, value=k, default=k == view.sort)
                for k, v in {"date": "По дате", "due": "По дедлайну", "name": "По названию"}.items()
            ]
        )
        self.add_item(discord.ui.Label(text="Сортировка", component=self.sort))
        if not personal:
            self.assignee = discord.ui.UserSelect(min_values=0, required=False)
            self.add_item(discord.ui.Label(text="Ответственный", component=self.assignee))

    async def on_submit(self, interaction):
        v = self.view
        if self.personal:
            v.check(interaction)
        else:
            require_organizer(v.bot, interaction, user_id=v.user_id)
        raw = str(self.group).strip()
        if raw and (not raw.isascii() or not raw.isdecimal() or not 0 < int(raw) < 2**63):
            raise UserError("Укажи ID группы числом.")
        if self.personal and raw and not organizer(v.bot, interaction):
            raise UserError("Фильтр по группам доступен организатору.")
        v.group_filter = int(raw) if raw else None
        v.state_filter = next(iter(self.state.values), None)
        v.sort = self.sort.values[0]
        if not self.personal:
            v.assignee_filter = next((x.id for x in self.assignee.values), None)
        v.page = 0
        await replace_view(interaction, v)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


def filter_rows(rows, view):
    def group_matches(row):
        return not view.group_filter or view.group_filter in row["group_ids"]

    picked = [
        row
        for row in rows
        if group_matches(row)
        and (not view.state_filter or row["display_state"] == view.state_filter)
    ]
    if view.sort == "name":
        return sorted(picked, key=lambda r: (r["title"].casefold(), r["id"]))
    field = {"date": "starts", "due": "deadline"}[view.sort]
    return sorted(picked, key=lambda r: (r[field] is None, r[field] or 0, r["id"]))


class MyWorkspace(ResultsView):
    def __init__(self, bot, user_id, interaction):
        super().__init__(bot, user_id)
        self.private = False
        self.admin = organizer(bot, interaction)
        self.group_filter = self.state_filter = None
        self.sort = "due"
        self.section = "task"

    def check(self, interaction):
        if interaction.guild_id != self.bot.config.guild_id or interaction.user.id != self.user_id:
            raise UserError("Открой свою сводку на сервере.")
        if self.admin and not organizer(self.bot, interaction):
            raise UserError("Открой /я заново после изменения роли.")

    async def interaction_check(self, interaction):
        try:
            self.check(interaction)
        except UserError as exc:
            await error_reply(interaction, exc)
            return False
        return True

    async def render(self):
        uid = self.user_id
        membership = (
            "(SELECT json_group_array(m.group_id) FROM event_groups m WHERE m.event_id=e.id)"
        )
        if self.section == "event":
            rows = await self.bot.db.rows(
                f"""
                SELECT e.id,e.title,e.state,e.deadline,e.starts,{membership} AS groups
                FROM events e WHERE e.archived=0 AND (:admin OR ({EVENT_SIDE}='MEM' AND
                (e.discord_id IS NOT NULL OR EXISTS (SELECT 1 FROM attendance
                 WHERE event_id=e.id AND user_id=:uid AND status='present'))))
                AND ((:admin AND creator_id=:uid) OR EXISTS (SELECT 1 FROM event_assignees
                    WHERE event_id=e.id AND user_id=:uid)
                OR EXISTS (SELECT 1 FROM interests WHERE event_id=e.discord_id AND user_id=:uid)
                OR EXISTS (SELECT 1 FROM attendance WHERE event_id=e.id AND user_id=:uid)
                OR EXISTS (SELECT 1 FROM event_credits WHERE event_id=e.id AND user_id=:uid))
            """,
                {"uid": uid, "admin": self.admin},
            )
            for row in rows:
                row["display_state"] = "planning" if row["state"] == "live" else row["state"]
                row["label"] = EVENT_STATES[row["state"]]
        else:
            rows = await self.bot.db.rows(
                f"""
                SELECT t.id,t.title,t.state,t.conclusion,t.deadline,e.starts,
                       {membership} AS groups,
                       (SELECT assigned_by FROM task_assignees
                        WHERE task_id=t.id AND user_id=:uid) AS assigner
                FROM tasks t JOIN events e ON e.id=t.event_id
                WHERE t.archived=0 AND e.archived=0 AND (
                    (:admin AND t.creator_id=:uid) OR EXISTS (
                        SELECT 1 FROM task_assignees a WHERE a.task_id=t.id
                        AND (a.user_id=:uid OR (:admin AND a.assigned_by=:uid))))
            """,
                {"uid": uid, "admin": self.admin},
            )
            for row in rows:
                stage = task_stage(row)
                row["display_state"] = {
                    "todo": "draft",
                    "doing": "planning",
                    "done": "ready",
                    "completed": "done",
                    "canceled": "canceled",
                }[stage]
                row["label"] = TASK_STATE_LABELS[stage]
        import json

        for row in rows:
            row["group_ids"] = json.loads(row["groups"])
        rows = filter_rows(rows, self)
        total = max(1, (len(rows) + 7) // 8)
        self.page = min(self.page, total - 1)
        shown = rows[self.page * 8 : self.page * 8 + 8]
        embed = discord.Embed(
            title="Моя работа" if self.admin else "Мои задачи и события",
            description="Связанные события" if self.section == "event" else "Задачи и назначения",
            color=0xA878FF,
        )
        self.clear_items()
        for row in shown:
            date = row["deadline"] or row["starts"]
            trailer = f" · <t:{date}:f>" if date else ""
            if row.get("assigner"):
                trailer += f" · назначил <@{row['assigner']}>"
            embed.add_field(
                name=f"#{row['id']} · {row['title']}", value=row["label"] + trailer, inline=False
            )
        if not shown:
            embed.description += "\nСписок пуст."
        elif self.admin or self.section == "task":
            picker = discord.ui.Select(
                placeholder="Открыть карточку",
                row=0,
                options=[
                    discord.SelectOption(label=f"#{r['id']} {r['title']}"[:100], value=str(r["id"]))
                    for r in shown
                ],
            )

            async def open_item(interaction):
                self.check(interaction)
                item_id = int(picker.values[0])
                if self.section == "event":
                    require_organizer(self.bot, interaction, user_id=uid)
                    view = TaskView(self.bot, uid, item_id, return_to=self)
                elif self.admin:
                    require_organizer(self.bot, interaction, user_id=uid)
                    view = TaskSettings(self.bot, uid, item_id)
                else:
                    view = MemberTask(self.bot, self.bot.config.guild_id, uid, item_id)
                await replace_view(interaction, view)

            picker.callback = open_item
            self.add_item(picker)
        self.page_controls(total)
        for label, section in (("Задачи", "task"), ("События", "event")):
            button = discord.ui.Button(label=label, row=1, disabled=section == self.section)

            async def flip(interaction, key=section):
                self.section, self.page = key, 0
                await replace_view(interaction, self)

            button.callback = flip
            self.add_item(button)
        filter_button = discord.ui.Button(label="Фильтры", row=1)

        async def open_filter(interaction):
            await interaction.response.send_modal(ListFilter(self, personal=True))

        filter_button.callback = open_filter
        self.add_item(filter_button)
        embed.set_footer(text=f"{self.page + 1}/{total} · всего {len(rows)}")
        return embed
