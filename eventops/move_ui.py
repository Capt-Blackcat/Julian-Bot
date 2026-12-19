"""Private task transfer picker and single-use confirmation."""

import discord

from .domain import UserError, task_code
from .select_search import OptionQuery
from .task_move import inspect_move, move_task
from .ui import (
    ResultsView,
    SafeView,
    add_back_button,
    consume_confirmation,
    escaped,
    event_number,
    matching_events,
    replace_view,
    require_organizer,
)


class Destinations(ResultsView):
    def __init__(self, card, *, loose=False, query=""):
        super().__init__(card.bot, card.user_id)
        self.card, self.loose, self.query = card, loose, query

    async def choices(self):
        task = await self.card.load_task()
        source = task["event_id"]
        if self.loose:
            groups = await self.bot.planner.groups(side="ADM")
            number = event_number(self.query)
            rows = [
                (-g["id"], f"#{g['id']} · {g['name']}")
                for g in groups
                if -g["id"] != source
                and (number == g["id"] or self.query.casefold() in g["name"].casefold())
            ]
            return [r for r in rows if number == -r[0]] or rows
        projects = await matching_events(self.bot, self.query, kind="project")
        return [
            (p["id"], f"{task_code(p)} · {p['title']}")
            for p in projects
            if p["id"] != source and p["state"] not in ("done", "canceled")
        ]

    async def preview(self, i, destination):
        require_organizer(self.bot, i, user_id=self.user_id)
        async with self.bot.db.transaction() as conn:
            plan = await inspect_move(conn, self.card.task_id, destination)
        await replace_view(i, MoveConfirmation(self, plan))

    async def render(self):
        self.clear_items()
        rows = await self.choices()
        total = max(1, (len(rows) + 19) // 20)
        self.page = min(self.page, total - 1)
        title = "Без проекта · выбери группу" if self.loose else "Выбери проект назначения"
        embed = discord.Embed(title=title, color=0xA878FF)
        if rows:
            picker = discord.ui.Select(
                placeholder=title,
                row=0,
                options=[
                    discord.SelectOption(label=label[:100], value=str(eid))
                    for eid, label in rows[self.page * 20 : self.page * 20 + 20]
                ],
            )

            async def select(i):
                await self.preview(i, int(picker.values[0]))

            picker.callback = select
            self.add_item(picker)
        else:
            embed.description = "Нет доступных вариантов. Измени запрос или выбери другой способ."
        if total > 1:
            self.page_controls(total)
            embed.set_footer(text=f"{self.page + 1}/{total}")
        search = discord.ui.Button(label="Найти", emoji="🔎", row=2)

        async def open_search(i):
            async def apply(submit, query):
                require_organizer(self.bot, submit, user_id=self.user_id)
                result = Destinations(self.card, loose=self.loose, query=query)
                matches = await result.choices()
                if query and len(matches) == 1:
                    await result.preview(submit, matches[0][0])
                else:
                    await replace_view(submit, result)

            await i.response.send_modal(OptionQuery(apply))

        search.callback = open_search
        self.add_item(search)
        switch = discord.ui.Button(
            label="В проект" if self.loose else "Без проекта · в группу", row=2
        )

        async def toggle(i):
            await replace_view(i, Destinations(self.card, loose=not self.loose))

        switch.callback = toggle
        self.add_item(switch)
        add_back_button(self, self.card, label="К задаче", row=2)
        return embed


class MoveConfirmation(SafeView):
    def __init__(self, parent, plan):
        super().__init__(parent.bot, parent.user_id)
        self.card, self.plan = parent.card, plan
        add_back_button(self, parent, label="Назад", row=0, close=True)

    async def render(self):
        plan = self.plan
        text = (
            f"**{escaped(plan['name'])}** · подзадач {len(plan['rows']) - 1}\n"
            f"{escaped(plan['source']['name'])} → {escaped(plan['target']['name'])}"
        )
        if plan["parent"]:
            text += "\nЗадача отделится от родительской."
        if plan["source"]["groups"] != plan["target"]["groups"]:
            text += "\nГрупповые напоминания будут использовать настройки новой группы."
        return discord.Embed(title="📦 Переместить задачу?", description=text, color=0xA878FF)

    @discord.ui.button(label="Переместить", style=discord.ButtonStyle.primary, row=0)
    async def confirm(self, i, button):
        require_organizer(self.bot, i, user_id=self.user_id)
        if not await consume_confirmation(self, i):
            return
        try:
            await move_task(self.bot.db, self.plan, self.user_id)
        except UserError as error:
            await i.edit_original_response(
                content=str(error), embed=await self.card.render(), view=self.card
            )
            return
        self.card.event_view = None
        embed = await self.card.render()
        embed.set_footer(text="Задача перемещена")
        await i.edit_original_response(embed=embed, view=self.card)
        from .live_tasks import refresh_panels

        await refresh_panels(self.bot, {self.plan[k]["id"] for k in ("source", "target")})
