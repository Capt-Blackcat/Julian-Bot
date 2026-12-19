"""Фильтры списков событий и личная панель /я."""

import json
import time

import discord

from .domain import (
    ENTRY_NAMES,
    EVENT_SIDE,
    EVENT_STATES,
    TASK_GROUP,
    TASK_STATE_LABELS,
    UserError,
    entry_kind,
    event_stage,
    task_code,
    task_filter_stage,
    task_stage,
)
from .select_search import SearchableModal, SearchableSelect
from .task_dm import MemberTask
from .ui import (
    ResultsView,
    TaskSettings,
    TaskView,
    add_back_button,
    error_reply,
    escaped,
    organizer,
    replace_view,
    require_organizer,
)


async def open_filters(interaction, view, *, personal=False):
    groups = await view.bot.planner.groups() if not personal or view.admin else []
    await interaction.response.send_modal(ListFilter(view, personal=personal, groups=groups))


class ListFilter(SearchableModal, title="Фильтры"):
    def __init__(self, view, *, personal=False, groups=()):
        super().__init__(timeout=600)
        self.view, self.personal = view, personal
        self.group = None
        if not personal or view.admin:
            self.group = discord.ui.TextInput(
                required=False,
                max_length=65,
                default=getattr(view, "group_text", "") if view.group_filter else None,
                placeholder="Например, Разработка или #3",
            )
            if 0 < len(groups) <= 25:
                self.group = SearchableSelect(
                    placeholder="Все группы",
                    min_values=0,
                    required=False,
                    options=[
                        discord.SelectOption(
                            label=f"#{g['id']} · {g['name']}"[:100],
                            value=str(g["id"]),
                            default=g["id"] == view.group_filter,
                        )
                        for g in groups
                    ],
                )
            self.add_item(discord.ui.Label(text="Название или номер группы", component=self.group))
        tasks = getattr(view, "section", None) == "task"
        self.state = SearchableSelect(
            min_values=0,
            required=False,
            options=[
                discord.SelectOption(label=v, value=k, default=k == view.state_filter)
                for k, v in {
                    "draft": "В очереди"
                    if tasks
                    else "В планах / в очереди"
                    if personal and view.section != "event"
                    else "В планах",
                    "planning": "В работе",
                    **(
                        {"blocked": "Проблема"}
                        if tasks or personal and view.section != "event"
                        else {}
                    ),
                    "done": "Завершено",
                    "canceled": "Отменено",
                }.items()
            ],
        )
        self.add_item(discord.ui.Label(text="Статус", component=self.state))
        self.sort = SearchableSelect(
            options=[
                discord.SelectOption(label=v, value=k, default=k == view.sort)
                for k, v in {"date": "По дате", "due": "По дедлайну", "name": "По названию"}.items()
            ]
        )
        self.add_item(discord.ui.Label(text="Сортировка", component=self.sort))
        self.relation = None
        if personal and (tasks and view.admin or view.section == "event"):
            self.relation = discord.ui.Select(
                options=[
                    discord.SelectOption(label=label, value=key, default=view.relation == key)
                    for key, label in (
                        (
                            ("assigned", "Назначены мне"),
                            ("created_by_me", "Созданы мной"),
                            ("delegated", "Назначены мной"),
                        )
                        if tasks
                        else [("assigned", "Отвечаю я"), ("participating", "Участвую")]
                        + (
                            [("created", "Созданы мной"), ("delegated", "Назначены мной другим")]
                            if view.admin
                            else []
                        )
                    )
                ]
            )
            self.add_item(discord.ui.Label(text="Моё участие", component=self.relation))
        if not personal:
            defaults = []
            if view.assignee_filter:
                kind = (
                    discord.SelectDefaultValueType.role
                    if getattr(view, "assignee_role", False)
                    else discord.SelectDefaultValueType.user
                )
                defaults = [discord.SelectDefaultValue(id=view.assignee_filter, type=kind)]
            self.assignee = discord.ui.MentionableSelect(
                min_values=0, required=False, placeholder="Все люди и роли", default_values=defaults
            )
            self.add_item(discord.ui.Label(text="Ответственный", component=self.assignee))

    async def search_access(self, interaction):
        if self.personal:
            self.view.check(interaction)
        else:
            require_organizer(self.view.bot, interaction, user_id=self.view.user_id)

    async def on_submit(self, interaction):
        v = self.view
        if self.personal:
            v.check(interaction)
        else:
            require_organizer(v.bot, interaction, user_id=v.user_id)
        raw = (
            next(iter(self.group.values), "")
            if isinstance(self.group, discord.ui.Select)
            else (str(self.group).strip() if self.group is not None else "")
        )
        if self.personal and raw and not organizer(v.bot, interaction):
            raise UserError("Фильтр по группам доступен организатору.")
        group = None
        if raw:
            from .ui import event_number

            number = event_number(raw)
            group = (
                await v.bot.planner.group_by_id(number)
                if number
                else await v.bot.planner.group(raw)
            )
            if not group:
                raise UserError("Группа не найдена. Укажи её название или номер.")
        v.group_filter = group["id"] if group else None
        v.group_text = group["name"] if group else ""
        v.state_filter = next(iter(self.state.values), None)
        v.sort = self.sort.values[0]
        if self.relation:
            v.relation = self.relation.values[0]
        if not self.personal:
            selected = next(iter(self.assignee.values), None)
            v.assignee_filter = getattr(selected, "id", None)
            v.assignee_role = isinstance(selected, discord.Role)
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
    def __init__(self, bot, user_id, *, admin, return_to=None):
        super().__init__(bot, user_id)
        self.private = False
        self.admin = admin
        self.return_to = return_to
        self.group_filter = self.state_filter = None
        self.sort = "due"
        self.section = "overview"
        self.relation = "assigned"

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

    async def records(self, kind, roles=None):
        from .domain import member_roles

        params = {
            "uid": self.user_id,
            "admin": self.admin,
            "roles": json.dumps(
                await member_roles(self.bot, self.user_id) if roles is None else roles
            ),
        }
        task_role = (
            "EXISTS (SELECT 1 FROM json_each(t.role_ids) WHERE value IN "
            "(SELECT value FROM json_each(:roles)))"
        )
        event_role = task_role.replace("t.role_ids", "e.role_ids")
        # A later edit to another role must not change who assigned this one.
        role_actor = """coalesce(json_extract(t.role_assigners,'$.'||role.value),t.creator_id)"""
        incoming_role = f"""EXISTS (SELECT 1 FROM json_each(t.role_ids) role
            WHERE role.value IN (SELECT value FROM json_each(:roles))
            AND {role_actor} IS NOT :uid)"""
        outgoing_role = f"""EXISTS (SELECT 1 FROM json_each(t.role_ids) role
            WHERE {role_actor}=:uid)"""
        membership = (
            "(SELECT json_group_array(m.group_id) FROM event_groups m WHERE m.event_id=e.id)"
        )
        if kind == "event":
            rows = await self.bot.db.rows(
                f"""
                WITH personal AS (
                    SELECT e.id,e.title,e.state,e.deadline,e.starts,e.project,{EVENT_SIDE} AS side,
                        {TASK_GROUP.replace("t.event_id", "e.id")}, {membership} AS groups,
                        (e.creator_id=:uid AND :admin) AS created,
                        (:admin AND (EXISTS (SELECT 1 FROM event_assignees
                            WHERE event_id=e.id AND user_id!=:uid)
                            OR e.role_ids!='[]' OR e.lead_id!=:uid)
                            AND coalesce((SELECT a.actor_id FROM audit a WHERE a.event_id=e.id
                                AND a.action='event.edit' AND (json_type(a.detail,'$.assignees')
                                IS NOT NULL OR json_type(a.detail,'$.roles') IS NOT NULL
                                OR json_type(a.detail,'$.lead') IS NOT NULL)
                                ORDER BY a.id DESC LIMIT 1),e.creator_id)=:uid) AS delegated,
                        EXISTS (SELECT 1 FROM event_assignees
                            WHERE event_id=e.id AND user_id=:uid) OR {event_role}
                            OR e.lead_id=:uid AS assigned,
                        (EXISTS (SELECT 1 FROM meeting_invitees m
                                 WHERE m.event_id=e.id AND m.revision=e.meeting_revision
                                 AND m.user_id=:uid)
                         OR EXISTS (SELECT 1 FROM interests
                                 WHERE event_id=e.discord_id AND user_id=:uid)
                         OR EXISTS (SELECT 1 FROM attendance WHERE event_id=e.id AND user_id=:uid)
                         OR EXISTS (SELECT 1 FROM contribution_grants
                                    WHERE event_id=e.id AND user_id=:uid)) AS participating
                    FROM events e WHERE e.archived=0 AND (:admin OR e.project=0)
                    AND (:admin OR ({EVENT_SIDE}='MEM' AND
                        (e.discord_id IS NOT NULL OR EXISTS (SELECT 1 FROM attendance
                            WHERE event_id=e.id AND user_id=:uid AND status='present'))))
                )
                SELECT * FROM personal WHERE created OR assigned OR participating OR delegated
                """,
                params,
            )
            for row in rows:
                row["display_state"] = event_stage(row["state"])
                row["label"] = EVENT_STATES[row["state"]]
                row["relation"] = " · ".join(
                    label
                    for flag, label in (
                        ("created", "создано мной"),
                        ("delegated", "назначено мной другим"),
                        ("assigned", "я в ответственных"),
                        ("participating", "я участвую"),
                    )
                    if row[flag]
                )
        else:
            rows = await self.bot.db.rows(
                f"""
                SELECT t.id,t.title,t.state,t.conclusion,t.problem,t.deadline,{EVENT_SIDE} AS side,
                       {TASK_GROUP}, e.state AS parent_state, t.creator_id=:uid AS created_by_me,
                       EXISTS (SELECT 1 FROM task_assignees a WHERE a.task_id=t.id
                           AND a.assigned_by=:uid)
                       OR {outgoing_role} AS delegated,
                       CASE WHEN :admin OR {EVENT_SIDE}='MEM' THEN e.starts END AS starts,
                       {membership} AS groups,
                       (SELECT assigned_by FROM task_assignees
                        WHERE task_id=t.id AND user_id=:uid) AS assigner,
                       EXISTS (SELECT 1 FROM task_assignees
                        WHERE task_id=t.id AND user_id=:uid AND assigned_by IS NOT :uid)
                        OR {incoming_role} AS assigned
                FROM tasks t JOIN events e ON e.id=t.event_id
                WHERE t.archived=0 AND e.archived=0 AND (
                    (:admin AND (t.creator_id=:uid OR {outgoing_role})) OR {task_role} OR EXISTS (
                        SELECT 1 FROM task_assignees a WHERE a.task_id=t.id
                        AND (a.user_id=:uid OR (:admin AND a.assigned_by=:uid))))
                """,
                params,
            )
            for row in rows:
                stage = task_stage(row)
                row["display_state"] = task_filter_stage(row)
                row["label"] = TASK_STATE_LABELS[stage]
                row["relation"] = "мне назначено" if row["assigned"] else "в моей работе"
                if self.admin:
                    if row["created_by_me"]:
                        row["relation"] += " · создано мной"
                    if row["delegated"]:
                        row["relation"] += " · назначено мной"
                if row["assigner"]:
                    row["relation"] += f" · назначил <@{row['assigner']}>"
        for row in rows:
            row["group_ids"] = json.loads(row["groups"]) if self.admin else []
            row["kind"] = kind
            row["short_name"] = f"{task_code(row, row['side'])} · {row['title']}"
        return rows

    def summary(self, embed, tasks, events, deadlines):
        now = int(time.time())
        active = sorted(
            (
                r
                for r in tasks
                if r["assigned"]
                and r["display_state"] not in ("done", "canceled")
                and r["parent_state"] not in ("done", "canceled")
            ),
            key=lambda r: (r["deadline"] is None, r["deadline"] or 0, r["id"]),
        )
        upcoming = sorted(
            (
                r
                for r in events
                if r["starts"]
                and r["starts"] >= now
                and r["state"] not in ("done", "canceled")
                and not r["project"]
            ),
            key=lambda r: (r["starts"], r["id"]),
        )
        groups = [
            ("⏳ Активное с дедлайном", deadlines),
            ("📋 Мои активные задачи без срока", active),
            ("🗓 Предстоящие миты и события" if self.admin else "🗓 Предстоящие события", upcoming),
            ("📌 Другие назначения", events),
        ]
        seen = set()
        sections = []
        # Show upcoming events together, including those with a deadline.
        upcoming_ids = {r["id"] for r in upcoming}
        for label, rows in groups:
            unique = []
            for row in rows:
                if rows is deadlines and row["kind"] == "event" and row["id"] in upcoming_ids:
                    continue
                key = (row["kind"], row["id"])
                if key not in seen:
                    unique.append(row)
                    seen.add(key)
            sections.append((label, unique))
        page_size = 2
        total = max(1, max((len(rows) + page_size - 1) // page_size for _, rows in sections))
        self.page = min(self.page, total - 1)
        for label, rows in sections:
            lines = []
            for row in rows[self.page * page_size : (self.page + 1) * page_size]:
                due = f" · срок <t:{row['deadline']}:d>" if row["deadline"] else ""
                start = (
                    f" · <t:{row['starts']}:f>" if row["kind"] == "event" and row["starts"] else ""
                )
                kind = (
                    ENTRY_NAMES[entry_kind(row)].capitalize() + " · "
                    if row["kind"] == "event"
                    else ""
                )
                lines.append(
                    f"**{kind}{escaped(row['short_name'])[:220]}**{start}{due}\n"
                    f"{row['label']} · {row['relation']}"
                )
            embed.add_field(
                name=f"{label} · {len(rows)}", value="\n".join(lines) or "—", inline=False
            )
        self.page_controls(total, row=3)
        embed.set_footer(text=f"Сводка · {self.page + 1}/{total}")

    async def render(self):
        from .dashboard import OrganizerDashboard, action

        self.clear_items()
        embed = discord.Embed(
            title="🧭 Моя работа" if self.admin else "📋 Мои задачи и события",
            color=0xA878FF if self.admin else 0x4DB6AC,
        )
        from .domain import member_roles

        roles = await member_roles(self.bot, self.user_id)
        tasks = await self.records("task", roles) if self.section != "event" else []
        tasks = [
            r
            for r in tasks
            if r[self.relation if self.section == "task" else "assigned"]
            and (
                self.state_filter in ("done", "canceled")
                or (
                    r["display_state"] not in ("done", "canceled")
                    and r["parent_state"] not in ("done", "canceled")
                )
            )
        ]
        events = await self.records("event", roles) if self.section != "task" else []
        events = [
            r
            for r in events
            if (self.section == "event" or not r["project"])
            and r[self.relation if self.section == "event" else "assigned"]
            and (self.state_filter or r["state"] not in ("done", "canceled"))
        ]
        deadlines = sorted(
            (
                row
                for row in tasks + events
                if row["deadline"] is not None and row["display_state"] not in ("done", "canceled")
            ),
            key=lambda row: row["deadline"],
        )
        if self.section == "overview":
            self.summary(embed, tasks, events, deadlines)
        else:
            rows = filter_rows(
                {"task": tasks, "event": events, "due": deadlines}[self.section], self
            )
            self.add_records(embed, rows)

        sections = [
            ("Задачи", "📋", "task"),
            ("Миты и события" if self.admin else "События", "🗓", "event"),
        ]
        sections = [("Сводка", "🧭", "overview"), *sections]
        if self.admin:
            sections.append(("Дедлайны", "⏳", "due"))
        for label, emoji, section in sections:

            async def flip(interaction, target=section):
                self.check(interaction)
                self.relation = "assigned"
                self.section, self.page = target, 0
                self.group_filter = self.state_filter = None
                self.sort = "due"
                await replace_view(interaction, self)

            button = action(self, label, emoji, 1, flip, primary=section == self.section)
            button.disabled = section == self.section

        if self.section != "overview":

            async def open_filter(interaction):
                self.check(interaction)
                await open_filters(interaction, self, personal=True)

            action(self, "Фильтры", "🔎", 1, open_filter)
        from .reputation_ui import PersonalReputation

        async def reputation(i):
            self.check(i)
            await replace_view(i, PersonalReputation(self.bot, self.user_id, parent=self))

        action(self, "Репутация", "⚖️", 2, reputation)
        if self.admin:

            async def dashboard(interaction):
                self.check(interaction)
                await replace_view(interaction, OrganizerDashboard(self.bot, self.user_id))

            action(self, "Панель организатора", "⚙️", 2, dashboard, primary=True)
        elif self.return_to is not None:
            add_back_button(self, self.return_to, label="В кабинет", row=2)
        return embed

    def add_records(self, embed, rows):
        uid = self.user_id
        total = max(1, (len(rows) + 7) // 8)
        self.page = min(self.page, total - 1)
        shown = rows[self.page * 8 : self.page * 8 + 8]
        for row in shown:
            due = row["deadline"] or row["starts"]
            when = f" · <t:{due}:f>" if due else ""
            embed.add_field(
                name=escaped(row["short_name"])[:256],
                value=f"{row['label']}{when} · {row['relation']}",
                inline=False,
            )
        if not shown:
            embed.description = "Список пуст."
        elif self.admin or self.section == "task":
            options = [
                discord.SelectOption(
                    label=r["short_name"][:100],
                    description=r["title"][:100],
                    value=f"{r['kind']}:{r['id']}",
                )
                for r in rows
            ]
            picker = SearchableSelect(
                placeholder="Открыть карточку",
                row=0,
                options=options[self.page * 8 : (self.page + 1) * 8],
                search_options=options,
            )

            async def open_item(interaction, value):
                self.check(interaction)
                kind, item_id = value.split(":")
                if kind == "event":
                    require_organizer(self.bot, interaction, user_id=uid)
                    view = TaskView(self.bot, uid, int(item_id), return_to=self)
                elif self.admin:
                    require_organizer(self.bot, interaction, user_id=uid)
                    view = TaskSettings(self.bot, uid, int(item_id))
                else:
                    view = MemberTask(
                        self.bot, self.bot.config.guild_id, uid, int(item_id), member_only=True
                    )
                await replace_view(interaction, view)

            picker.navigate(open_item)
            self.add_item(picker)
        self.page_controls(total, row=3)
        embed.set_footer(text=f"{self.page + 1}/{total} · всего {len(rows)}")
