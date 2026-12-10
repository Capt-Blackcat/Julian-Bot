"""Управление назначенной задачей через связанное с получателем сообщение."""

import time
from uuid import uuid4

import discord

from .access import staff
from .bot_feedback import interaction_text
from .domain import TASK_STATE_LABELS, UserError, assigned_member, assignee_ids, task_stage
from .ui import consume_confirmation, error_reply, escaped, parse_deadline


async def task_access(bot, task_id, user_id, guild_id, *, member_only=False):
    guild = bot.get_guild(guild_id) if guild_id == bot.config.guild_id else None
    if guild is None:
        raise UserError("Задача недоступна.")
    try:
        member = await guild.fetch_member(user_id)
    except discord.HTTPException as exc:
        raise UserError("Задача недоступна.") from exc
    task = await bot.planner.task(task_id)
    admin = not (member_only or member.bot) and staff(guild, member, bot.config.organizer_role_id)
    if not task or member.bot or not (admin or assigned_member(task, member)):
        raise UserError("Задача недоступна.")
    task["viewer_roles"] = [r.id for r in member.roles]
    return task, admin


async def task_link(bot, task_id, recipient):
    token = uuid4().hex
    await bot.db.write(
        "INSERT INTO task_links(token,guild_id,task_id,recipient,expires) VALUES(?,?,?,?,?)",
        (token, bot.config.guild_id, task_id, recipient, int(time.time()) + 30 * 86400),
    )
    view = discord.ui.View(timeout=None)
    view.add_item(
        OpenTask(discord.ui.Button(label="Открыть задачу", custom_id=f"julian:task:{token}"), token)
    )
    return view


class OpenTask(
    discord.ui.DynamicItem[discord.ui.Button], template=r"julian:task:(?P<token>[a-f0-9]{32})"
):
    def __init__(self, item, token):
        super().__init__(item)
        self.token = token

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(item, match["token"])

    async def callback(self, interaction):
        bot = interaction.client
        try:
            if interaction.guild_id is not None:
                raise UserError("Открой ссылку на задачу в ЛС.")
            await interaction.response.defer(ephemeral=True, thinking=True)
            row = await bot.db.one(
                "SELECT * FROM task_links WHERE token=? AND recipient=? AND expires>unixepoch()",
                (self.token, interaction.user.id),
            )
            if not row:
                raise UserError("Ссылка недоступна или срок истёк. Открой /я на сервере.")
            view = MemberTask(bot, row["guild_id"], row["recipient"], row["task_id"])
            await interaction.followup.send(
                content=interaction_text(interaction),
                embed=await view.render(),
                view=view,
                ephemeral=True,
            )
        except Exception as exc:
            await error_reply(interaction, exc)


class MemberTask(discord.ui.View):
    def __init__(self, bot, guild_id, user_id, task_id, *, member_only=False):
        super().__init__(timeout=600)
        self.bot, self.guild_id, self.user_id, self.task_id = bot, guild_id, user_id, task_id
        self.member_only = member_only
        self.revision = None
        for item in self.admin_items:
            self.remove_item(item)

    @property
    def admin_items(self):
        return (
            self.edit_fields,
            self.links,
            self.archive,
            self.cancel,
            self.clone,
            self.notice,
            self.reminders,
            self.advanced,
        )

    async def admin_check(self, interaction):
        task, admin = await self.check(interaction)
        if not admin:
            raise UserError("Действие недоступно.")
        return task

    async def load_task(self):
        task, admin = await self.current_access()
        if not admin:
            raise UserError("Действие недоступно.")
        return task

    async def check(self, interaction):
        if interaction.user.id != self.user_id or interaction.guild_id not in (None, self.guild_id):
            raise UserError("Задача недоступна.")
        return await self.current_access()

    async def current_access(self):
        return await task_access(
            self.bot, self.task_id, self.user_id, self.guild_id, member_only=self.member_only
        )

    async def render(self):
        task, admin = await self.current_access()
        self.revision = task["revision"]
        for item in self.admin_items:
            if admin and item not in self.children:
                self.add_item(item)
            elif not admin:
                self.remove_item(item)
        due = f"<t:{task['deadline']}:f>" if task["deadline"] else "без срока"
        info = [f"{TASK_STATE_LABELS[task_stage(task)]} · {due}", escaped(task["description"])]
        if admin or task["side"] == "MEM":
            info.insert(0, escaped(task["event_title"]))
        if admin:
            info.append("Ответственные · " + " ".join(f"<@{uid}>" for uid in assignee_ids(task)))
        if task["problem"]:
            info.append("⛔ " + escaped(task["problem"]))
        return discord.Embed(
            title=f"Задача #{self.task_id} · {task['title']}",
            description="\n".join(info)[:4000],
            color=0xA878FF,
        )

    async def mutate(self, interaction, state, problem=None):
        revision = self.revision
        task, admin = await self.check(interaction)
        await interaction.response.defer()
        await self.bot.planner.change_task(
            self.task_id,
            self.user_id,
            state=state,
            problem=problem,
            assigned_only=not admin,
            actor_roles=task["viewer_roles"],
            expected=revision,
        )
        await interaction.edit_original_response(embed=await self.render(), view=self)

    @discord.ui.button(label="В работу")
    async def start(self, interaction, button):
        await self.mutate(interaction, "doing")

    @discord.ui.button(label="Завершить", style=discord.ButtonStyle.success)
    async def done(self, interaction, button):
        await self.mutate(interaction, "completed")

    @discord.ui.button(label="В очередь")
    async def reset(self, interaction, button):
        await self.mutate(interaction, "todo")

    @discord.ui.button(label="Проблема", row=1)
    async def block(self, interaction, button):
        await self.check(interaction)
        await interaction.response.send_modal(TaskBlock(self))

    @discord.ui.button(label="Обновить", row=1)
    async def refresh(self, interaction, button):
        await self.check(interaction)
        await interaction.response.defer()
        await interaction.edit_original_response(embed=await self.render(), view=self)

    @discord.ui.button(label="Поля задачи", row=1)
    async def edit_fields(self, interaction, button):
        task, admin = await self.check(interaction)
        if not admin:
            raise UserError("Действие недоступно.")
        await interaction.response.send_modal(EditTask(self, task))

    @discord.ui.button(label="Связи", row=2)
    async def links(self, interaction, button):
        task = await self.admin_check(interaction)
        await interaction.response.send_modal(EditLinks(self, task))

    @discord.ui.button(label="В архив", row=2, style=discord.ButtonStyle.danger)
    async def archive(self, interaction, button):
        await self.admin_check(interaction)
        await interaction.response.send_message(
            interaction_text(interaction, f"Архивировать задачу #{self.task_id} с подзадачами?"),
            view=ConfirmTaskAction(self, "archive"),
            ephemeral=True,
        )

    @discord.ui.button(label="Отменить", row=2)
    async def cancel(self, interaction, button):
        await self.admin_check(interaction)
        await interaction.response.send_message(
            interaction_text(interaction, f"Отменить задачу #{self.task_id}?"),
            view=ConfirmTaskAction(self, "cancel"),
            ephemeral=True,
        )

    @discord.ui.button(label="Клонировать", row=2)
    async def clone(self, interaction, button):
        from .clone_ui import open_clone

        await open_clone(interaction, self, "task")

    @discord.ui.button(label="Уведомить", row=2)
    async def notice(self, interaction, button):
        from .deliveries import TaskNoticeDM

        await self.admin_check(interaction)
        await interaction.response.send_modal(TaskNoticeDM(self))

    @discord.ui.button(label="Напоминания", row=3)
    async def reminders(self, interaction, button):
        from .task_reminders import ReminderDM

        task = await self.admin_check(interaction)
        await interaction.response.send_modal(ReminderDM(self, task))

    @discord.ui.button(label="Все действия", row=1)
    async def advanced(self, interaction, button):
        _, admin = await self.check(interaction)
        if not admin:
            raise UserError("Действие недоступно.")
        await interaction.response.send_message(
            interaction_text(
                interaction,
                f"Для выбора ролей, пользователей и каналов открой "
                f"[сервер](https://discord.com/channels/{self.guild_id}) "
                f"и введи **/с задача открыть задача:{self.task_id}**.",
            ),
            ephemeral=True,
        )

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)


class TaskBlock(discord.ui.Modal, title="Причина блокировки"):
    reason = discord.ui.TextInput(
        label="Что мешает?",
        placeholder="Опиши препятствие",
        max_length=800,
        style=discord.TextStyle.paragraph,
    )

    def __init__(self, view):
        super().__init__(timeout=600)
        self.view = view

    async def on_submit(self, interaction):
        await self.view.mutate(interaction, "blocked", str(self.reason))

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class EditTask(discord.ui.Modal, title="Поля задачи"):
    def __init__(self, view, task):
        super().__init__(timeout=600)
        self.view, self.revision = view, task["revision"]
        self.title_input = discord.ui.TextInput(
            label="Название",
            placeholder="Что нужно сделать?",
            default=task["title"],
            max_length=160,
        )
        self.description = discord.ui.TextInput(
            label="Описание",
            default=task["description"],
            placeholder="Результат, контекст или ссылка",
            max_length=1500,
            required=False,
            style=discord.TextStyle.paragraph,
        )
        from .ui import datetime_input

        self.due = discord.ui.TextInput(
            label="Дедлайн",
            placeholder="20.4 19:00",
            required=False,
            max_length=40,
            default=datetime_input(task["deadline"], view.bot.config.timezone)
            if task["deadline"]
            else None,
        )
        self.people = discord.ui.TextInput(
            label="ID ответственных через пробел",
            placeholder="Например, 123456789012345678",
            required=False,
            max_length=540,
            default=" ".join(map(str, assignee_ids(task))) or None,
        )
        self.add_item(self.title_input)
        self.add_item(self.description)
        self.add_item(self.due)
        self.add_item(self.people)

    async def on_submit(self, interaction):
        from .access import verified_member

        task = await self.view.admin_check(interaction)
        guild = self.view.bot.get_guild(self.view.guild_id)
        raw = str(self.people).split()
        if len(raw) > 25 or any(
            not v.isascii() or not v.isdecimal() or not 0 < int(v) < 2**63 for v in raw
        ):
            raise UserError("Допустимы до 25 ID участников.")
        people = sorted(set(map(int, raw)))
        await interaction.response.defer()
        for uid in set(people) - set(assignee_ids(task)):
            if not await verified_member(guild, uid):
                raise UserError("Один из ответственных недоступен.")
        due = parse_deadline(str(self.due), self.view.bot.config.timezone)
        await self.view.bot.planner.change_task(
            self.view.task_id,
            self.view.user_id,
            title=str(self.title_input),
            description=str(self.description),
            deadline=due,
            owner=people,
            expected=self.revision,
        )
        await interaction.edit_original_response(embed=await self.view.render(), view=self.view)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class EditLinks(discord.ui.Modal, title="Связи задачи"):
    def __init__(self, view, task):
        super().__init__(timeout=600)
        self.view, self.revision = view, task["revision"]
        self.parent = discord.ui.TextInput(
            label="ID родителя или пусто",
            placeholder="Номер родительской задачи, например 12",
            max_length=19,
            required=False,
            default=str(task["parent_id"] or ""),
        )
        self.dependency = discord.ui.TextInput(
            label="ID зависимости или пусто",
            placeholder="Номер задачи, которую нужно завершить первой",
            max_length=19,
            required=False,
            default=str(task["depends_on"] or ""),
        )
        self.add_item(self.parent)
        self.add_item(self.dependency)

    async def on_submit(self, interaction):
        await self.view.admin_check(interaction)
        parent, dep = str(self.parent).strip(), str(self.dependency).strip()
        for value in (parent, dep):
            if value and (
                not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63
            ):
                raise UserError("Укажи ID задач числами.")
        await interaction.response.defer()
        await self.view.bot.planner.change_task(
            self.view.task_id,
            self.view.user_id,
            parent=int(parent) if parent else None,
            dependency=int(dep) if dep else None,
            expected=self.revision,
        )
        await interaction.edit_original_response(embed=await self.view.render(), view=self.view)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class ConfirmTaskAction(discord.ui.View):
    def __init__(self, card, action):
        super().__init__(timeout=120)
        self.card, self.action, self.revision = card, action, card.revision

    @discord.ui.button(label="Подтвердить", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        card = self.card
        await card.admin_check(interaction)
        if not await consume_confirmation(self, interaction):
            return
        if self.action == "archive":
            await card.bot.planner.remove_task(card.task_id, card.user_id, expected=self.revision)
        else:
            await card.bot.planner.change_task(
                card.task_id, card.user_id, state="canceled", expected=self.revision
            )
        await interaction.edit_original_response(
            content=interaction_text(interaction, "Действие выполнено."), view=None
        )

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)
