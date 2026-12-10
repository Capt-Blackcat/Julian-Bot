import json

import discord

from .access import staff_channel
from .bot_feedback import interaction_text
from .domain import UserError, audit, fetch_one, record_change, require_task
from .notifications import TEXT_CHANNEL_TYPES, checked_offsets, destination, event_offsets
from .reminder_intervals import EXAMPLE
from .select_search import SearchableModal, SearchableSelect
from .ui import default_users, error_reply, require_organizer, selected_channel, selected_people


async def save_schedule(db, actor, mode, *, task_id=None, group_id=None, config=None, guild=None):
    if mode not in ("off", "custom", "group") or not (task_id or group_id):
        raise UserError("Выбери режим и объект.")
    if mode == "custom":
        if not config or not config["offsets"]:
            raise UserError("Укажи хотя бы один интервал.")
        offsets = checked_offsets(config["offsets"], "task_deadline")
        recipients = config.get("users", []) or (
            [config["user_id"]] if config.get("user_id") else []
        )
        if len(recipients) > 25 or any(
            type(uid) is not int or not 0 < uid < 2**63 for uid in recipients
        ):
            raise UserError("Допустимы до 25 действительных ID участников.")
        if not config["channel_id"] and not recipients:
            raise UserError("Выбери канал или адресатов ЛС.")
        config = config | {"offsets": offsets, "users": sorted(set(recipients))}
        data = json.dumps(config)
    else:
        data = None
    async with db.transaction() as conn:
        if guild and mode == "custom" and config["channel_id"]:
            side = await fetch_one(
                conn,
                "SELECT g.side FROM groups g WHERE g.id=? OR g.id IN ("
                "SELECT eg.group_id FROM event_groups eg JOIN tasks t ON t.event_id=eg.event_id "
                "WHERE t.id=?) LIMIT 1",
                (group_id if not task_id else None, task_id),
            )
            if (
                side
                and side["side"] == "ADM"
                and not staff_channel(guild, guild.get_channel(config["channel_id"]))
            ):
                raise UserError("Для задач ADM выбери канал, закрытый для @everyone.")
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


class ReminderForm(SearchableModal, title="Напоминания о сроке задач"):
    def __init__(
        self, bot, user_id, *, task=None, group_id=None, wizard=None, saved=None, groups=()
    ):
        super().__init__(timeout=600)
        self.bot, self.user_id, self.group_id = bot, user_id, group_id
        self.task, self.wizard = task, wizard
        mode = task["reminder_mode"] if task and task["reminder_mode"] != "off" else "custom"
        saved = saved or {}
        choices = [("off", "Выключить"), ("custom", "Свои напоминания")]
        if task:
            self.title = "Напоминания о сроке задачи"
            choices.append(("group", "По правилам группы"))
        self.mode = SearchableSelect(
            options=[
                discord.SelectOption(label=label, value=key, default=key == mode)
                for key, label in choices
            ]
        )
        self.add_item(
            discord.ui.Label(
                text="Режим", component=self.mode, description="«Выключить» удаляет правило."
            )
        )
        if task:
            group = task["reminder_group"] or (groups[0]["id"] if len(groups) == 1 else None)
            if 0 < len(groups) <= 25:
                self.group = SearchableSelect(
                    placeholder="Выбери группу задачи",
                    min_values=0,
                    required=False,
                    options=[
                        discord.SelectOption(
                            label=f"#{r['id']} · {r['name']}",
                            value=str(r["id"]),
                            default=r["id"] == group,
                        )
                        for r in groups
                    ],
                )
            else:
                self.group = discord.ui.TextInput(
                    default=str(group) if group else None,
                    placeholder="Например, #3",
                    required=False,
                    max_length=20,
                )
            self.add_item(
                discord.ui.Label(
                    text="Группа",
                    component=self.group,
                    description="Для режима «По правилам группы».",
                )
            )
        self.intervals = discord.ui.TextInput(
            required=False,
            max_length=240,
            placeholder=EXAMPLE,
            default=", ".join(f"{n} мин" for n in saved.get("offsets", [])) or None,
        )
        self.channel = discord.ui.ChannelSelect(
            placeholder="Найди канал по названию",
            default_values=[
                discord.SelectDefaultValue(
                    id=saved["channel_id"], type=discord.SelectDefaultValueType.channel
                )
            ]
            if saved.get("channel_id")
            else [],
            min_values=0,
            required=False,
            channel_types=TEXT_CHANNEL_TYPES,
        )
        self.user = discord.ui.UserSelect(
            placeholder="Найди участников",
            default_values=default_users(
                saved.get("users") or ([saved["user_id"]] if saved.get("user_id") else [])
            ),
            min_values=0,
            max_values=25,
            required=False,
        )
        for label, component, hint in (
            (
                "За сколько напоминать",
                self.intervals,
                "В режиме «Свои напоминания». Числа без подписи означают минуты.",
            ),
            (
                "Куда отправлять напоминания",
                self.channel,
                "Для задач ADM выбери закрытый канал. Без канала укажи адресатов ЛС.",
            ),
            (
                "Кому отправлять ЛС",
                self.user,
                "Напоминания получат только ответственные за задачу.",
            ),
        ):
            self.add_item(discord.ui.Label(text=label, component=component, description=hint))

    @classmethod
    async def for_task(cls, card, task):
        groups = await card.bot.db.rows(
            "SELECT g.id,g.name FROM event_groups m JOIN groups g ON g.id=m.group_id "
            "WHERE m.event_id=? AND g.archived=0 ORDER BY g.name_key LIMIT 26",
            (task["event_id"],),
        )
        return cls(
            card.bot,
            card.user_id,
            task=task,
            groups=groups,
            saved=json.loads(task["reminder_config"] or "{}"),
        )

    @classmethod
    async def for_group(cls, card, group_id):
        row = await card.bot.db.one(
            "SELECT task_reminders FROM groups WHERE id=? AND archived=0", (group_id,)
        )
        if row is None:
            raise UserError("Группа недоступна.")
        return cls(
            card.bot,
            card.user_id,
            group_id=group_id,
            saved=json.loads(row["task_reminders"] or "{}"),
        )

    async def search_access(self, interaction):
        if self.wizard:
            self.wizard.check(interaction)
        else:
            require_organizer(self.bot, interaction, user_id=self.user_id)

    async def on_submit(self, interaction):
        if self.wizard:
            self.wizard.check(interaction)
        else:
            require_organizer(self.bot, interaction, user_id=self.user_id)
        mode = self.mode.values[0]
        group = self.group_id
        config = None
        if mode == "group":
            raw = (
                next(iter(self.group.values), "")
                if isinstance(self.group, discord.ui.Select)
                else str(self.group).strip().removeprefix("#")
            )
            if not raw.isascii() or not raw.isdecimal() or not 0 < int(raw) < 2**63:
                raise UserError("Выбери группу задачи.")
            group = int(raw)
        if mode == "custom":
            channel = selected_channel(self.channel)
            if channel:
                destination(interaction.guild, channel, actor=interaction.user)
            config = {
                "offsets": event_offsets(str(self.intervals)),
                "channel_id": channel,
                "user_id": None,
                "users": selected_people(interaction, self.user.values),
                "role_id": None,
            }
        await interaction.response.defer(ephemeral=not self.wizard)
        if self.wizard:
            self.wizard.check(interaction)
        else:
            require_organizer(self.bot, interaction, user_id=self.user_id)
        await save_schedule(
            self.bot.db,
            self.user_id,
            mode,
            task_id=self.task["id"] if self.task else None,
            guild=interaction.guild,
            group_id=group,
            config=config,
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
        label="За сколько напоминать",
        placeholder=EXAMPLE,
        max_length=240,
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
        self.offsets.default = ", ".join(f"{n} мин" for n in config.get("offsets", []))
        self.channel.default = str(config.get("channel_id") or "")
        users = config.get("users") or ([config["user_id"]] if config.get("user_id") else [])
        self.users.default = " ".join(map(str, users))

    async def on_submit(self, interaction):
        card = self.view
        task = await card.admin_check(interaction)
        mode = {"выкл": "off", "свои": "custom", "группа": "group"}.get(
            str(self.mode).strip().lower()
        )
        group, channel = str(self.group).strip(), str(self.channel).strip()
        users = str(self.users).split()
        values = [x for x in [group, channel, *users] if x]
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
            "offsets": event_offsets(str(self.offsets)) if mode == "custom" else None,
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
