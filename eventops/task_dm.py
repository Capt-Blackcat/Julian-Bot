"""Управление назначенной задачей через связанное с получателем сообщение."""

import time
from uuid import uuid4

import discord

from .access import staff
from .domain import TASK_STATE_LABELS, UserError, assignee_ids, task_stage
from .ui import error_reply, escaped


async def task_access(bot, task_id, user_id, guild_id):
    guild = bot.get_guild(guild_id) if guild_id == bot.config.guild_id else None
    if guild is None:
        raise UserError("Задача недоступна.")
    try:
        member = await guild.fetch_member(user_id)
    except discord.HTTPException as exc:
        raise UserError("Задача недоступна.") from exc
    task = await bot.planner.task(task_id)
    admin = not member.bot and staff(guild, member, bot.config.organizer_role_id)
    if not task or member.bot or not (admin or user_id in assignee_ids(task)):
        raise UserError("Задача недоступна.")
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
            await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)
        except Exception as exc:
            await error_reply(interaction, exc)


class MemberTask(discord.ui.View):
    def __init__(self, bot, guild_id, user_id, task_id):
        super().__init__(timeout=600)
        self.bot, self.guild_id, self.user_id, self.task_id = bot, guild_id, user_id, task_id
        self.revision = None
        self.remove_item(self.edit_fields)
        self.remove_item(self.advanced)

    async def check(self, interaction):
        if interaction.user.id != self.user_id or interaction.guild_id not in (None, self.guild_id):
            raise UserError("Задача недоступна.")
        return await task_access(self.bot, self.task_id, self.user_id, self.guild_id)

    async def render(self):
        task, admin = await task_access(self.bot, self.task_id, self.user_id, self.guild_id)
        self.revision = task["revision"]
        for item in (self.edit_fields, self.advanced):
            if admin and item not in self.children:
                self.add_item(item)
            elif not admin:
                self.remove_item(item)
        due = f"<t:{task['deadline']}:f>" if task["deadline"] else "без срока"
        info = [f"{TASK_STATE_LABELS[task_stage(task)]} · {due}", escaped(task["description"])]
        if admin or task["side"] == "MEM":
            info.insert(0, escaped(task["event_title"]))
        if task["problem"]:
            info.append("⛔ " + escaped(task["problem"]))
        return discord.Embed(
            title=f"Задача #{self.task_id} · {task['title']}",
            description="\n".join(info)[:4000],
            color=0xA878FF,
        )

    async def mutate(self, interaction, state, problem=None):
        revision = self.revision
        _, admin = await self.check(interaction)
        await interaction.response.defer()
        await self.bot.planner.change_task(
            self.task_id,
            self.user_id,
            state=state,
            problem=problem,
            assigned_only=not admin,
            expected=revision,
        )
        await interaction.edit_original_response(embed=await self.render(), view=self)

    @discord.ui.button(label="В работу")
    async def start(self, interaction, button):
        await self.mutate(interaction, "doing")

    @discord.ui.button(label="Готово", style=discord.ButtonStyle.success)
    async def done(self, interaction, button):
        await self.mutate(interaction, "done")

    @discord.ui.button(label="В черновик")
    async def reset(self, interaction, button):
        await self.mutate(interaction, "todo")

    @discord.ui.button(label="Завершить")
    async def complete(self, interaction, button):
        await self.mutate(interaction, "completed")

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

    @discord.ui.button(label="Все действия", row=1)
    async def advanced(self, interaction, button):
        _, admin = await self.check(interaction)
        if not admin:
            raise UserError("Действие недоступно.")
        await interaction.response.send_message(
            f"Для выбора ролей, пользователей и каналов открой "
            f"[сервер](https://discord.com/channels/{self.guild_id}) "
            f"и введи **/задача открыть задача:{self.task_id}**.",
            ephemeral=True,
        )

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)


class TaskBlock(discord.ui.Modal, title="Причина блокировки"):
    reason = discord.ui.TextInput(
        label="Что мешает?", max_length=800, style=discord.TextStyle.paragraph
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
            label="Название", default=task["title"], max_length=160
        )
        self.description = discord.ui.TextInput(
            label="Описание",
            default=task["description"],
            max_length=1500,
            required=False,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(self.title_input)
        self.add_item(self.description)

    async def on_submit(self, interaction):
        _, admin = await self.view.check(interaction)
        if not admin:
            raise UserError("Действие недоступно.")
        await interaction.response.defer()
        await self.view.bot.planner.change_task(
            self.view.task_id,
            self.view.user_id,
            title=str(self.title_input),
            description=str(self.description),
            expected=self.revision,
        )
        await interaction.edit_original_response(embed=await self.view.render(), view=self.view)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)
