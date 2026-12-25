"""Per-item ADM notification routes and persistent, anchored repeat schedules."""

import logging
import re
import time

import discord

from .access import staff, staff_channel
from .bot_feedback import dm_text
from .deliveries import store_delivery
from .domain import (
    EVENT_SIDE,
    UserError,
    active_task,
    assigned_member,
    audience_ids,
    audit,
    fetch_one,
)
from .notifications import destination, event_notice, mention_content
from .reminder_intervals import format_offset, parse_offsets
from .select_search import SearchableModal, SearchableSelect
from .ui import SafeView, error_reply, escaped, require_organizer

DAY = 86400
log = logging.getLogger(__name__)


def interval(text):
    if not text.strip():
        return 0
    match = re.fullmatch(
        r"([0-9]{1,3})\s*(д|день|дня|дней|нед|неделя|неделю|недели|недель)?", text.strip().lower()
    )
    if match:
        days = int(match[1]) * (7 if (match[2] or "").startswith("нед") else 1)
        if 1 <= days <= 365:
            return days
    raise UserError("Укажи от 1 до 365 дней, например 2 дня или 1 неделя.")


async def settings(db, kind, subject):
    return await db.one("SELECT * FROM adm_notices WHERE kind=? AND subject_id=?", (kind, subject))


async def subject_row(conn, kind, subject):
    if kind not in ("event", "task"):
        raise UserError("Неизвестный тип уведомления.")
    task = kind == "task"
    source = "t" if task else "e"
    join = "JOIN tasks t ON t.event_id=e.id" if task else ""
    extra = "AND t.archived=0 AND t.state!='done'" if task else ""
    item = await fetch_one(
        conn,
        f"""SELECT e.id AS event_id,{source}.title,e.starts,{source}.deadline,{source}.role_ids,
            {int(not task)} AND e.project AS project,
            (SELECT group_concat(user_id) FROM {kind}_assignees
             WHERE {kind}_id={source}.id) AS assignees
            FROM events e {join} WHERE {source}.id=? AND e.archived=0
            AND e.state NOT IN ('done','canceled') AND {EVENT_SIDE}='ADM' {extra}""",
        (subject,),
    )
    if item and item["project"]:
        # For a project, default delivery follows the owners of its open tasks.
        audience = await fetch_one(
            conn,
            """WITH open_tasks AS (
                SELECT id,role_ids FROM tasks WHERE event_id=? AND archived=0 AND state!='done'
            )
            SELECT (SELECT count(*) FROM open_tasks) AS task_count,
                (SELECT group_concat(DISTINCT user_id) FROM task_assignees
                 WHERE task_id IN (SELECT id FROM open_tasks)) AS assignees,
                (SELECT json_group_array(DISTINCT value)
                 FROM open_tasks, json_each(open_tasks.role_ids)) AS role_ids""",
            (subject,),
        )
        item.update(audience)
    return item


def recipients(guild, rule, item):
    rid = rule["role_id"]
    if rid:
        role = guild.get_role(rid)
        if not role or rid == guild.id:
            raise UserError("Выбери существующую роль, кроме @everyone.")
        return sorted({m.id for m in role.members if not m.bot})
    return audience_ids(guild, item)


def validate_channel(bot, guild, actor, rule, item):
    if not rule["channel_id"]:
        recipients(guild, rule, item)
        return None, None
    channel, role = destination(guild, rule["channel_id"], rule["role_id"], actor=actor)
    if (rule["kind"] == "task" or item["project"]) and not staff_channel(
        guild, channel, bot.config.organizer_role_id
    ):
        raise UserError("Для задачи или проекта ADM выбери канал, закрытый для @everyone.")
    return channel, role


async def queue(conn, guild, rule, item, operation, *, timing=None, scheduled=True):
    if item["project"] and not item["task_count"]:
        return
    ids = recipients(guild, rule, item)
    if not ids and not rule["channel_id"]:
        return
    data = {
        "source": "adm_notice",
        "kind": rule["kind"],
        "id": rule["subject_id"],
        "revision": rule["revision"],
        "role": rule["role_id"],
        "audience_role": rule["role_id"],
        "timing": timing,
    }
    targets = [("channel", rule["channel_id"], data)] if rule["channel_id"] else []
    targets.extend(("dm", uid, data) for uid in ids)
    if not scheduled and len(targets) > 50:
        raise UserError("Для отправки сейчас доступно до 49 участников и один канал.")
    await store_delivery(conn, operation, rule["actor_id"], targets, scheduled=scheduled)


async def save(bot, guild, actor, rule, expected, mode, *, now=None):
    now = int(time.time()) if now is None else now
    kind, subject = rule["kind"], rule["subject_id"]
    if (
        mode not in ("off", "now", "later")
        or rule["actor_id"] != actor.id
        or guild.id != bot.config.guild_id
        or actor.bot
        or not staff(guild, actor, bot.config.organizer_role_id)
    ):
        raise UserError("Открой свои настройки на сервере Julian.")
    async with bot.db.transaction() as conn:
        item = await subject_row(conn, kind, subject)
        if not item:
            raise UserError("Нужна открытая карточка ADM.")
        if mode != "off":
            validate_channel(bot, guild, actor, rule, item)
            if (
                mode == "later"
                and not (rule["days"] or rule.get("delay_minutes"))
                and (kind == "task" or item["project"])
            ):
                raise UserError("Укажи период повторов.")
            if mode == "now" and item["project"] and not item["task_count"]:
                raise UserError("В проекте нет открытых задач для отправки.")
        previous = await fetch_one(
            conn, "SELECT revision FROM adm_notices WHERE kind=? AND subject_id=?", (kind, subject)
        )
        if (previous or {}).get("revision") != expected:
            raise UserError("Настройки изменились. Открой карточку заново.")
        await conn.execute("DELETE FROM adm_notices WHERE kind=? AND subject_id=?", (kind, subject))
        if mode != "off":
            days = rule["days"]
            delay = rule.get("delay_minutes", 0)
            first = delay * 60 or days * DAY
            await conn.execute(
                "INSERT INTO adm_notices"
                "(kind,subject_id,channel_id,role_id,actor_id,days,next_at,revision,delay_minutes) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    kind,
                    subject,
                    rule["channel_id"] or 0,
                    rule["role_id"],
                    actor.id,
                    days,
                    now + first if first else None,
                    rule["revision"],
                    delay,
                ),
            )
            if mode == "now":
                await queue(conn, guild, rule, item, f"adm:{rule['revision']}", scheduled=False)
        await audit(
            conn,
            item["event_id"],
            actor.id,
            f"{kind}.adm_notice",
            {
                "mode": mode,
                "channel": rule["channel_id"],
                "role": rule["role_id"],
                "days": rule["days"],
            },
            task_id=subject if kind == "task" else None,
        )


async def run_due(db, guild, now):
    rows = await db.rows(
        "SELECT * FROM adm_notices WHERE next_at<=? ORDER BY next_at LIMIT 50", (now,)
    )
    for rule in rows:
        try:
            async with db.transaction() as conn:
                period = rule["days"] * DAY
                due = rule["next_at"]
                # Skip missed periods after downtime, preserving the original cadence.
                following = due + ((now - due) // period + 1) * period if period else None
                cur = await conn.execute(
                    "UPDATE adm_notices SET next_at=? WHERE kind=? AND subject_id=? "
                    "AND revision=? AND next_at=?",
                    (following, rule["kind"], rule["subject_id"], rule["revision"], due),
                )
                if not cur.rowcount:
                    continue
                item = await subject_row(conn, rule["kind"], rule["subject_id"])
                if item and (not rule["role_id"] or guild.get_role(rule["role_id"])):
                    await queue(conn, guild, rule, item, f"auto-adm:{rule['revision']}:{due}")
        except UserError as exc:
            log.warning("ADM reminder %s deferred: %s", rule["revision"], exc)


async def route_event(db, guild, row, kind, minutes):
    """Override the audience, keeping the event/group/server reminder times."""
    async with db.transaction() as conn:
        rule = await fetch_one(
            conn,
            "SELECT * FROM adm_notices WHERE kind='event' AND subject_id=?",
            (row["event_id"],),
        )
        from .meetings import route_reminder

        if kind == "internal" and await route_reminder(conn, guild, row["event_id"], minutes):
            return True
        if not rule:
            return False
        key = f"auto-adm:{kind}:{row['event_id']}:{row['due']}:{minutes}"
        if await fetch_one(conn, "SELECT 1 FROM deliveries WHERE operation=? LIMIT 1", (key,)):
            return True
        item = await subject_row(conn, "event", row["event_id"])
        if item and not item["project"]:
            await queue(conn, guild, rule, item, key, timing=[kind, row["due"], minutes])
        return True


async def delivery(bot, guild, data, member, channel, role, is_staff):
    """Recheck the active rule and recipients when the queue actually sends."""
    kind, subject = data["kind"], data["id"]
    task = kind == "task"
    async with bot.db.transaction() as conn:
        rule = await fetch_one(
            conn,
            "SELECT * FROM adm_notices WHERE kind=? AND subject_id=? AND revision=?",
            (kind, subject, data["revision"]),
        )
        item = await subject_row(conn, kind, subject)
        if not rule or not item:
            return None
        if member:
            if rule["role_id"] and not any(r.id == rule["role_id"] for r in member.roles):
                return None
            if not rule["role_id"] and not assigned_member(item, member):
                return None
            if not task and await fetch_one(
                conn,
                "SELECT 1 FROM muted_planner_reminders WHERE event_id=? AND user_id=?",
                (subject, member.id),
            ):
                return None
        elif channel.id != rule["channel_id"] or getattr(role, "id", None) != rule["role_id"]:
            return None
    private = (
        not is_staff if member else not staff_channel(guild, channel, bot.config.organizer_role_id)
    )
    if (task or item["project"]) and channel and private:
        return None
    if item["project"]:
        from .deliveries import open_project_tasks, project_report

        project = await bot.planner.event(subject)
        if not project or project["state"] in ("done", "canceled"):
            return None
        tasks = await open_project_tasks(bot, subject)
        if not tasks or (
            member
            and not rule["role_id"]
            and not any(assigned_member(task, member) for task in tasks)
        ):
            return None
        if channel:
            tags, allowed = mention_content(role, channel_mentions(guild, channel, item, role))
            body, options = project_report(bot, project, tasks, dm=False, prefix=tags)
            return channel, body, options | {"allowed_mentions": allowed}
        from .community_ui import entry_view

        body, options = project_report(bot, project, tasks, dm=True)
        return (
            member,
            body,
            options | {"view": entry_view(subject, ("mute_reminders", "Отключить напоминания"))},
        )
    from .notice_cards import meeting_notice, task_notice

    details = {}
    assigned = member and assigned_member(item, member)
    if task and (channel or is_staff or assigned):
        current = await bot.planner.task(subject)
        if not current or not active_task(current):
            return None
        details["embed"] = task_notice(current, show_context=bool(channel or is_staff))
    if not task and (not private or assigned):
        current = await bot.planner.event(subject)
        if not current or current["project"] or current["state"] in ("done", "canceled"):
            return None
        details["embed"] = meeting_notice(current)
    if data["timing"]:
        reminder, due, minutes = data["timing"]
        if item["deadline" if reminder == "event_deadline" else "starts"] != due:
            return None
        body = event_notice(guild.id, reminder, item | {"due": due}, private, minutes)
    else:
        title = "Задача" if task else "Событие"
        body = f"🔔 {title} ADM"
        if not private:
            body += f" #{subject} · **{escaped(item['title'])}**"
        if not task and item["starts"]:
            body += f"\nНачало · <t:{item['starts']}:F>"
        if item["deadline"]:
            body += f"\nСрок · <t:{item['deadline']}:F>"
    if channel:
        tags, allowed = mention_content(role, channel_mentions(guild, channel, item, role))
        return (
            channel,
            (f"{tags}\n{body}" if tags else body),
            {"allowed_mentions": allowed, **details},
        )
    target = guild.get_channel(rule["channel_id"]) if rule["channel_id"] else None
    if target and target.permissions_for(member).view_channel:
        body += f"\nКанал · <#{target.id}>"
    opts = {"allowed_mentions": discord.AllowedMentions.none(), **details}
    if not task:
        from .community_ui import entry_view

        opts["view"] = entry_view(subject, ("mute_reminders", "Отключить напоминания"))
    elif is_staff or assigned_member(item, member):
        from .task_dm import task_link

        opts["view"] = await task_link(bot, subject, member.id)
    return member, dm_text(body), opts


def channel_mentions(guild, channel, item, role):
    if role:
        return []
    people = []
    for uid in audience_ids(guild, item):
        person = guild.get_member(uid)
        if person and not person.bot and channel.permissions_for(person).view_channel:
            people.append(person)
            if item["project"] and len(people) == 50:
                break
    return people


def audience_label(rule, *, project=False):
    if rule["role_id"]:
        return f"<@&{rule['role_id']}>"
    return "Ответственные за открытые задачи" if project else "Ответственные"


def cadence(days):
    if not days:
        return "без повторов"
    if days == 1:
        return "ежедневно"
    if days == 7:
        return "раз в неделю"
    return f"раз в {days} дн."


async def add_controls(card, embed, kind, subject, row, *, project=False):
    saved = await settings(card.bot.db, kind, subject)
    if saved:
        next_time = f" · следующий повтор <t:{saved['next_at']}:R>" if saved["next_at"] else ""
        route = f"<#{saved['channel_id']}>" if saved["channel_id"] else "Только ЛС"
        embed.add_field(
            name="📣 Канал и ЛС",
            value=f"{route} · {audience_label(saved, project=project)} · "
            f"{cadence(saved['days'])}{next_time}",
            inline=False,
        )
    label = "Периодические напоминания" if kind == "task" or project else "Роль и повторы"
    button = discord.ui.Button(label=label, emoji="📣", row=row)

    async def open_form(interaction):
        require_organizer(card.bot, interaction, user_id=card.user_id)
        defaults = dict(saved or {})
        if defaults.get("role_id") and not interaction.guild.get_role(defaults["role_id"]):
            defaults["role_id"] = None
        if defaults.get("channel_id") and not interaction.guild.get_channel(defaults["channel_id"]):
            defaults["channel_id"] = None
        await interaction.response.send_modal(
            NoticeForm(card, kind, subject, defaults, project=project)
        )

    button.callback = open_form
    card.add_item(button)


class NoticeForm(SearchableModal, title="ADM · Канал и личные сообщения"):
    def __init__(self, card, kind, subject, saved, *, project=False):
        super().__init__(timeout=600)
        if project:
            self.title = "Периодические напоминания проекта"
        from .setup_wizard import channel_select, role_select

        self.card, self.kind, self.subject, self.expected = (
            card,
            kind,
            subject,
            saved.get("revision"),
        )
        self.mode = SearchableSelect(
            options=[
                discord.SelectOption(
                    label="Сохранить без отправки сейчас", value="later", default=bool(saved)
                ),
                discord.SelectOption(
                    label="Сохранить и отправить сейчас", value="now", default=not saved
                ),
                discord.SelectOption(label="Убрать правило и повторы", value="off"),
            ]
        )
        self.channel = channel_select(
            [discord.ChannelType.text, discord.ChannelType.news], saved.get("channel_id")
        )
        self.role = role_select(saved.get("role_id"))
        self.period = discord.ui.TextInput(
            placeholder="2 дня или 1 неделя",
            required=False,
            max_length=24,
            default=str(saved["days"]) if saved.get("days") else None,
        )
        self.delay = discord.ui.TextInput(
            placeholder="30 мин, 2 часа, 1 день или 1 неделя — выбери один интервал",
            required=False,
            max_length=30,
            default=format_offset(saved["delay_minutes"]) if saved.get("delay_minutes") else None,
        )
        self.add_item(discord.ui.Label(text="Напомнить через", component=self.delay))
        self.add_item(discord.ui.Label(text="Действие", component=self.mode))
        self.add_item(
            discord.ui.Label(
                text="Канал для упоминания",
                component=self.channel,
                description="Пусто — только ЛС. Для задач и проектов нужен закрытый канал.",
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Кого упоминать и уведомлять в ЛС",
                component=self.role,
                description=(
                    "Пусто — ответственные за открытые задачи."
                    if project
                    else "Пусто — ответственные. Роль заменяет их только в уведомлениях."
                ),
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Как часто повторять",
                component=self.period,
                description="Число означает дни. Пусто — без повторов.",
            )
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)

    async def search_access(self, interaction):
        require_organizer(self.card.bot, interaction, user_id=self.card.user_id)

    async def on_submit(self, interaction):
        card = self.card
        require_organizer(card.bot, interaction, user_id=card.user_id)
        mode = self.mode.values[0]
        try:
            delays = parse_offsets(str(self.delay)) if mode != "off" else None
        except ValueError as exc:
            raise UserError(str(exc)) from exc
        if delays is not None and (len(delays) != 1 or delays[0] == 0):
            raise UserError("Укажи один интервал от 1 минуты до 365 дней.")
        rule = dict(
            delay_minutes=(delays or [0])[0],
            kind=self.kind,
            subject_id=self.subject,
            actor_id=card.user_id,
            role_id=self.role.values[0].id if self.role.values else None,
            channel_id=self.channel.values[0].id if self.channel.values else None,
            days=interval(str(self.period)) if mode != "off" else 0,
            revision=interaction.id,
        )
        async with card.bot.db.transaction() as conn:
            item = await subject_row(conn, self.kind, self.subject)
        if not item:
            raise UserError("Нужна открытая карточка ADM.")
        embed = discord.Embed(title="📣 " + escaped(item["title"])[:220], color=0xA878FF)
        if mode == "off":
            embed.description = (
                "Убрать выбранный канал и повторы? Обычные настройки напоминаний останутся."
            )
        else:
            channel, _ = validate_channel(card.bot, interaction.guild, interaction.user, rule, item)
            if mode == "now" and item["project"] and not item["task_count"]:
                raise UserError("В проекте нет открытых задач для отправки.")
            count = len(recipients(interaction.guild, rule, item))
            if mode == "now" and count > 49:
                raise UserError(
                    "Сразу можно отправить до 49 ЛС и в канал. Выбери отправку по расписанию."
                )
            if count >= 1000:
                raise UserError("Слишком большая роль. Для одного правила доступно до 999 ЛС.")
            if (
                mode == "later"
                and (self.kind == "task" or item["project"])
                and not (rule["days"] or rule["delay_minutes"])
            ):
                raise UserError("Укажи период повторов или выбери отправку сейчас.")
            route = f"Канал · <#{channel.id}>" if channel else "Только ЛС"
            if rule["delay_minutes"]:
                route += f" · через {format_offset(rule['delay_minutes'])}"
            embed.description = (
                f"{route}\n"
                f"Упоминание и ЛС · {audience_label(rule, project=bool(item['project']))} "
                f"({count} чел. до проверки подписок)\nПовторы · {cadence(rule['days'])}\n"
                + (
                    "Первое сообщение уйдёт сразу."
                    if mode == "now"
                    else "Сейчас сообщений не будет."
                )
            )
            if item["project"]:
                embed.description += f"\nОткрытых задач сейчас · {item['task_count']}."
            elif self.kind == "event":
                if (
                    mode == "later"
                    and not rule["days"]
                    and not (item["starts"] or item["deadline"])
                ):
                    embed.description += (
                        "\nУ события нет дат. Укажи дату или включи повторы для отправки."
                    )
                embed.description += (
                    "\nНапоминания о старте и сроке события тоже пойдут этим адресатам."
                )
                if channel and not staff_channel(
                    interaction.guild, channel, card.bot.config.organizer_role_id
                ):
                    embed.description += "\nВ открытом канале название события скрыто."
            else:
                embed.description += "\nНапоминания о дедлайне задачи настраиваются отдельно."
        await interaction.response.edit_message(
            embed=embed, view=ConfirmNotice(card, rule, self.expected, mode)
        )


class ConfirmNotice(SafeView):
    def __init__(self, card, rule, expected, mode):
        super().__init__(card.bot, card.user_id)
        from .ui import add_back_button

        self.card, self.rule, self.expected, self.mode = card, rule, expected, mode
        add_back_button(self, card, label="Назад", row=0, close=True)

    @discord.ui.button(label="Подтвердить", style=discord.ButtonStyle.primary, row=0)
    async def confirm(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        from .ui import consume_confirmation

        if not await consume_confirmation(self, interaction):
            return
        await save(
            self.bot, interaction.guild, interaction.user, self.rule, self.expected, self.mode
        )
        await interaction.edit_original_response(embed=await self.card.render(), view=self.card)
        if self.mode == "now":
            await interaction.followup.send("Отправка поставлена в очередь.", ephemeral=True)
