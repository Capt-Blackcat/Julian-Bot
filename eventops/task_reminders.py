import json

import discord

from .access import staff_channel
from .bot_feedback import interaction_text
from .domain import UserError, audit, fetch_one, record_change, require_task
from .notifications import REMINDER_OFFSETS, destination
from .ui import error_reply, require_organizer


async def save_schedule(db, actor, mode, *, task_id=None, group_id=None, config=None, guild=None):
    if mode not in ("off", "custom", "group") or not (task_id or group_id):
        raise UserError("Выбери режим и объект.")
    if mode == "custom":
        if (
            not config
            or not config["offsets"]
            or (set(config["offsets"]) - REMINDER_OFFSETS.keys())
        ):
            raise UserError("Укажи хотя бы один интервал.")
        recipients = config.get("users", []) or (
            [config["user_id"]] if config.get("user_id") else []
        )
        if len(recipients) > 25 or any(
            type(uid) is not int or not 0 < uid < 2**63 for uid in recipients
        ):
            raise UserError("Допустимы до 25 действительных ID участников.")
        if not config["channel_id"] and not recipients:
            raise UserError("Выбери канал или адресатов ЛС.")
        config = config | {"users": sorted(set(recipients))}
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
            if mode == "custom" and config["users"]:
                assignees = {
                    row[0]
                    for row in await conn.execute_fetchall(
                        "SELECT user_id FROM task_assignees WHERE task_id=?", (task_id,)
                    )
                }
                from .domain import audience_ids

                if guild:
                    assignees.update(audience_ids(guild, task | {"assignees": None}))
                if not set(config["users"]) <= assignees:
                    raise UserError("Для личного напоминания выбери назначенных участников.")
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
    def __init__(self, bot, user_id, *, task_id=None, group_id=None, wizard=None, saved=None):
        super().__init__(timeout=600)
        self.bot, self.user_id, self.task_id, self.group_id = bot, user_id, task_id, group_id
        self.wizard = wizard
        saved = saved or {}
        choices = [("off", "Выключено"), ("custom", "Свои интервалы")]
        if task_id:
            choices.append(("group", "Наследовать настройки группы"))
        self.mode = discord.ui.Select(
            options=[
                discord.SelectOption(label=v, value=k, default=k == ("custom" if saved else "off"))
                for k, v in choices
            ]
        )
        self.group = discord.ui.TextInput(
            placeholder="Номер группы, например 3", required=False, max_length=19
        )
        self.offset = discord.ui.Select(
            min_values=0,
            max_values=3,
            required=False,
            options=[
                discord.SelectOption(
                    label=label, value=str(k), default=k in saved.get("offsets", [])
                )
                for k, label in REMINDER_OFFSETS.items()
            ],
        )
        self.channel = discord.ui.ChannelSelect(
            default_values=[discord.Object(saved["channel_id"])] if saved.get("channel_id") else [],
            min_values=0,
            required=False,
            channel_types=[discord.ChannelType.text],
        )
        self.user = discord.ui.UserSelect(
            default_values=[discord.Object(i) for i in saved.get("users", [])],
            min_values=0,
            max_values=25,
            required=False,
        )
        self.add_item(discord.ui.Label(text="Режим", component=self.mode))
        if task_id:
            self.add_item(discord.ui.Label(text="ID группы для наследования", component=self.group))
        self.add_item(discord.ui.Label(text="Интервалы", component=self.offset))
        self.add_item(discord.ui.Label(text="Канал", component=self.channel))
        self.add_item(discord.ui.Label(text="Адресаты ЛС", component=self.user))

    async def on_submit(self, interaction):
        if self.wizard:
            self.wizard.check(interaction)
        else:
            require_organizer(self.bot, interaction, user_id=self.user_id)
        mode = self.mode.values[0]
        group = self.group_id
        if mode == "group":
            raw = str(self.group).strip()
            if not raw.isascii() or not raw.isdecimal() or not 0 < int(raw) < 2**63:
                raise UserError("Укажи числовой ID группы.")
            group = int(raw)
        channel = self.channel.values[0].id if self.channel.values else None
        users = [user.id for user in self.user.values]
        if mode == "custom" and channel:
            dest, _ = destination(interaction.guild, channel, actor=interaction.user)
            if self.wizard:
                storage = await self.bot.db.one(
                    "SELECT side FROM groups WHERE id=? AND archived=0", (group,)
                )
                if (
                    storage
                    and storage["side"] == "ADM"
                    and not staff_channel(
                        interaction.guild, dest, self.bot.config.organizer_role_id
                    )
                ):
                    raise UserError("Укажи закрытый канал организаторов для группы ADM.")
        await interaction.response.defer(ephemeral=True)
        if self.wizard:
            self.wizard.check(interaction)
        await save_schedule(
            self.bot.db,
            self.user_id,
            mode,
            task_id=self.task_id,
            guild=interaction.guild,
            group_id=group,
            config={
                "offsets": [int(v) for v in self.offset.values],
                "channel_id": channel,
                "user_id": None,
                "users": users,
                "role_id": None,
            },
        )
        if self.wizard:
            await self.wizard.redraw(interaction)
        else:
            await interaction.followup.send(
                interaction_text(interaction, "Напоминания сохранены."), ephemeral=True
            )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class ReminderDM(discord.ui.Modal, title="Напоминания о задаче"):
    mode = discord.ui.TextInput(
        label="Режим: выкл, свои или группа",
        placeholder="Введи одно слово: выкл, свои или группа",
        max_length=8,
    )
    group = discord.ui.TextInput(
        label="ID группы для наследования",
        placeholder="Номер группы, например 3",
        max_length=19,
        required=False,
    )
    offsets = discord.ui.TextInput(
        label="Минуты до срока через пробел",
        placeholder="1440 60 15",
        max_length=12,
        required=False,
    )
    channel = discord.ui.TextInput(
        label="ID канала",
        placeholder="Скопируй ID текстового канала из Discord",
        max_length=19,
        required=False,
    )
    users = discord.ui.TextInput(
        label="ID ответственных через пробел",
        placeholder="Например, 123456789012345678",
        max_length=540,
        required=False,
    )

    def __init__(self, view, task):
        super().__init__(timeout=600)
        self.view = view
        self.mode.default = {"off": "выкл", "custom": "свои", "group": "группа"}[
            task["reminder_mode"]
        ]
        self.group.default = str(task["reminder_group"] or "")
        config = json.loads(task["reminder_config"] or "{}")
        self.offsets.default = " ".join(map(str, config.get("offsets", [])))
        self.channel.default = str(config.get("channel_id") or "")
        self.users.default = " ".join(map(str, config.get("users", [])))

    async def on_submit(self, interaction):
        card = self.view
        task = await card.admin_check(interaction)
        mode = {"выкл": "off", "свои": "custom", "группа": "group"}.get(
            str(self.mode).strip().lower()
        )
        group, channel = str(self.group).strip(), str(self.channel).strip()
        times, users = str(self.offsets).split(), str(self.users).split()
        values = [x for x in [group, channel, *times, *users] if x]
        if mode is None or any(
            not v.isascii() or not v.isdecimal() or not 0 < int(v) < 2**63 for v in values
        ):
            raise UserError("Выбери режим и введи числовые ID и интервалы.")
        await interaction.response.defer(ephemeral=True)
        if mode == "custom" and channel:
            guild = card.bot.get_guild(card.guild_id)
            actor = await guild.fetch_member(card.user_id)
            destination(guild, int(channel), actor=actor)
        config = {
            "channel_id": int(channel) if channel else None,
            "role_id": None,
            "user_id": None,
            "offsets": list(map(int, times)),
            "users": list(map(int, users)),
        }
        await save_schedule(
            card.bot.db,
            card.user_id,
            mode,
            task_id=task["id"],
            guild=card.bot.get_guild(card.guild_id),
            group_id=int(group) if group else None,
            config=config,
        )
        await interaction.followup.send(
            interaction_text(interaction, "Напоминания сохранены."), ephemeral=True
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)
