import json

import discord

from .domain import UserError, audit, fetch_one, record_change, require_task
from .notifications import REMINDER_OFFSETS, destination
from .ui import error_reply, require_organizer


async def save_schedule(db, actor, mode, *, task_id=None, group_id=None, config=None):
    if mode not in ("off", "custom", "group") or not (task_id or group_id):
        raise UserError("Выбери режим и объект.")
    if mode == "custom":
        if (
            not config
            or not config["offsets"]
            or (set(config["offsets"]) - REMINDER_OFFSETS.keys())
        ):
            raise UserError("Укажи хотя бы один интервал.")
        if not config["channel_id"] and not config["user_id"]:
            raise UserError("Выбери канал или адресата ЛС.")
        data = json.dumps(config)
    else:
        data = None
    async with db.transaction() as conn:
        if task_id:
            task = await require_task(conn, task_id)
            if mode == "group" and not await fetch_one(
                conn,
                "SELECT 1 FROM event_groups m JOIN groups g ON g.id=m.group_id "
                "WHERE m.event_id=? AND m.group_id=? AND g.archived=0",
                (task["event_id"], group_id),
            ):
                raise UserError("Выбери действующую группу этого события.")
            await conn.execute(
                "UPDATE tasks SET reminder_mode=?,reminder_group=?,reminder_config=?,"
                "reminders_enabled=? WHERE id=?",
                (mode, group_id if mode == "group" else None, data, int(mode != "off"), task_id),
            )
            await audit(
                conn, task["event_id"], actor, "task.reminders", {"reminder": mode}, task_id=task_id
            )
        else:
            if mode == "group":
                raise UserError("Выбери собственные настройки группы или отключение.")
            result = await conn.execute(
                "UPDATE groups SET task_reminders=? WHERE id=? AND archived=0", (data, group_id)
            )
            if not result.rowcount:
                raise UserError("Группа недоступна.")
            await record_change(
                conn, actor, "settings", "group.reminders", "group", group_id, {"mode": mode}
            )


class ReminderForm(discord.ui.Modal, title="Напоминания о задачах"):
    def __init__(self, bot, user_id, *, task_id=None, group_id=None):
        super().__init__(timeout=600)
        self.bot, self.user_id, self.task_id, self.group_id = bot, user_id, task_id, group_id
        choices = [("off", "Выключено"), ("custom", "Свои интервалы")]
        if task_id:
            choices.append(("group", "Наследовать настройки группы"))
        self.mode = discord.ui.Select(
            options=[discord.SelectOption(label=v, value=k) for k, v in choices]
        )
        self.group = discord.ui.TextInput(required=False, max_length=19)
        self.offset = discord.ui.Select(
            min_values=0,
            max_values=3,
            required=False,
            options=[
                discord.SelectOption(label=label, value=str(k))
                for k, label in REMINDER_OFFSETS.items()
            ],
        )
        self.channel = discord.ui.ChannelSelect(
            min_values=0, required=False, channel_types=[discord.ChannelType.text]
        )
        self.user = discord.ui.UserSelect(min_values=0, required=False)
        self.add_item(discord.ui.Label(text="Режим", component=self.mode))
        if task_id:
            self.add_item(discord.ui.Label(text="ID группы для наследования", component=self.group))
        self.add_item(discord.ui.Label(text="Интервалы", component=self.offset))
        self.add_item(discord.ui.Label(text="Канал", component=self.channel))
        self.add_item(discord.ui.Label(text="Адресат", component=self.user))

    async def on_submit(self, interaction):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        mode = self.mode.values[0]
        group = self.group_id
        if mode == "group":
            raw = str(self.group).strip()
            if not raw.isascii() or not raw.isdecimal() or not 0 < int(raw) < 2**63:
                raise UserError("Укажи числовой ID группы.")
            group = int(raw)
        channel = self.channel.values[0].id if self.channel.values else None
        user = self.user.values[0].id if self.user.values else None
        if mode == "custom" and channel:
            destination(interaction.guild, channel, actor=interaction.user)
        await interaction.response.defer(ephemeral=True)
        await save_schedule(
            self.bot.db,
            self.user_id,
            mode,
            task_id=self.task_id,
            group_id=group,
            config={
                "offsets": [int(v) for v in self.offset.values],
                "channel_id": channel,
                "user_id": user,
                "role_id": None,
            },
        )
        await interaction.followup.send("Напоминания сохранены.", ephemeral=True)

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)
