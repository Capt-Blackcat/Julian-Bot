"""Приглашения на миты и согласование времени в ЛС."""

import time

import discord

from .access import staff, staff_channel, verified_member
from .bot_feedback import dm_text
from .deliveries import store_delivery
from .domain import (
    EVENT_FIELDS,
    EVENT_STATES,
    UserError,
    assigned_member,
    audience_ids,
    audit,
    clean_entry,
    entry_kind,
    fetch_one,
    require_tasks_complete,
)
from .notice_cards import meeting_notice
from .notifications import destination
from .ui import (
    SafeView,
    add_back_button,
    add_event_stage,
    clear_dm_actions,
    consume_confirmation,
    display_groups,
    display_people,
    error_reply,
    escaped,
    parse_event_datetime,
    replace_view,
    require_organizer,
    selected_channel,
)


def leader(event):
    return event["lead_id"] or event["creator_id"] or event["owner_id"]


async def current(conn, eid, revision):
    event = await fetch_one(
        conn, f"SELECT {EVENT_FIELDS} FROM events e WHERE e.id=? AND archived=0", (eid,)
    )
    if (
        not event
        or entry_kind(event) != "meet"
        or event["project"]
        or event["state"] in ("done", "canceled")
        or event["meeting_revision"] != revision
        or event["starts"] is None
    ):
        raise UserError("Это приглашение устарело или мит закрыт.")
    return event


async def sent_to(conn, eid, revision):
    return {
        r[0]
        for r in await conn.execute_fetchall(
            "SELECT user_id FROM meeting_invitees WHERE event_id=? AND revision=?", (eid, revision)
        )
    }


async def enqueue(conn, guild, event, session, kind, *, proposal=0, minutes=None):
    eid, rev = event["id"], event["meeting_revision"]
    data = dict(
        source="meeting", id=eid, revision=rev, kind=kind, proposal=proposal, minutes=minutes
    )
    batch = 0
    if kind == "proposal":
        targets = [("dm", leader(event), data)]
    else:
        invited = set(audience_ids(guild, event))
        invited.discard(leader(event))
        prior = await sent_to(conn, eid, rev)
        if kind == "reminder":
            invited &= prior
        else:
            batch = len(prior)
            invited -= prior
            await conn.executemany(
                "INSERT INTO meeting_invitees VALUES(?,?,?)", [(eid, rev, uid) for uid in invited]
            )
        targets = [("dm", uid, data) for uid in sorted(invited)]
        targets.append(("channel", session["channel_id"], data))
    prefix = "auto-adm:meet" if kind in ("reminder", "update") else "meet"
    await store_delivery(
        conn,
        f"{prefix}:{eid}:{rev}:{kind}:{proposal}:{minutes}:{batch}",
        session["actor_id"],
        targets,
        scheduled=kind == "reminder" or kind == "update",
    )


async def invite(bot, guild, actor, eid, revision, channel_id, expected_people):
    if (
        guild.id != bot.config.guild_id
        or actor.bot
        or not staff(guild, actor, bot.config.organizer_role_id)
    ):
        raise UserError("Для приглашения нужны права организатора сервера.")
    channel, _ = destination(guild, channel_id, actor=actor)
    async with bot.db.transaction() as conn:
        event = await current(conn, eid, revision)
        if event["side"] == "ADM" and not staff_channel(guild, channel):
            raise UserError("Для приглашения выбери канал, закрытый для @everyone.")
        if not leader(event) or event["starts"] <= time.time():
            raise UserError("Укажи организатора и будущее начало мита.")
        ids = set(audience_ids(guild, event)) - {leader(event)}
        prior = await sent_to(conn, eid, revision)
        if not (ids - prior) or ids - prior != expected_people:
            raise UserError("Состав изменился или пуст. Открой предпросмотр заново.")
        session = await fetch_one(conn, "SELECT * FROM meeting_sessions WHERE event_id=?", (eid,))
        if session and session["channel_id"] != channel_id and session["sent_revision"] == revision:
            raise UserError(
                "Для дополнительных приглашений выбери ранее подтверждённый канал мита."
            )
        await conn.execute(
            "INSERT INTO meeting_sessions VALUES(?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET "
            "actor_id=excluded.actor_id,channel_id=excluded.channel_id,sent_revision=excluded.sent_revision",
            (eid, actor.id, channel_id, revision),
        )
        await enqueue(
            conn, guild, event, {"channel_id": channel_id, "actor_id": actor.id}, "invite"
        )
        await audit(
            conn,
            eid,
            actor.id,
            "meet.invite",
            {"recipients": len(ids - prior), "channel": channel_id},
        )


async def refresh_invitations(db, guild):
    rows = await db.rows(
        "SELECT e.id,e.meeting_revision FROM events e JOIN meeting_sessions s ON s.event_id=e.id "
        "WHERE e.archived=0 AND e.state NOT IN ('done','canceled') AND e.starts>unixepoch() "
        "AND s.sent_revision!=e.meeting_revision ORDER BY e.id LIMIT 50"
    )
    for row in rows:
        try:
            async with db.transaction() as conn:
                event = await current(conn, row["id"], row["meeting_revision"])
                session = await fetch_one(
                    conn, "SELECT * FROM meeting_sessions WHERE event_id=?", (event["id"],)
                )
                if session and session["sent_revision"] != event["meeting_revision"]:
                    await enqueue(conn, guild, event, session, "update")
                    await conn.execute(
                        "UPDATE meeting_sessions SET sent_revision=? WHERE event_id=?",
                        (event["meeting_revision"], event["id"]),
                    )
        except UserError:
            continue


async def route_reminder(conn, guild, eid, minutes):
    session = await fetch_one(conn, "SELECT * FROM meeting_sessions WHERE event_id=?", (eid,))
    if not session:
        return False
    event = await fetch_one(conn, f"SELECT {EVENT_FIELDS} FROM events e WHERE e.id=?", (eid,))
    if (
        event
        and entry_kind(event) == "meet"
        and not event["archived"]
        and event["state"] not in ("done", "canceled")
    ):
        await enqueue(conn, guild, event, session, "reminder", minutes=minutes)
    return True


async def access(conn, eid, revision, member, pid):
    event = await current(conn, eid, revision)
    if event["starts"] <= time.time():
        raise UserError("Время ответа на приглашение истекло.")
    session = await fetch_one(conn, "SELECT * FROM meeting_sessions WHERE event_id=?", (eid,))
    if not session or not member or member.bot:
        raise UserError("Приглашение недоступно.")
    proposal = None
    if pid:
        proposal = await fetch_one(
            conn,
            "SELECT * FROM meeting_proposals WHERE id=? AND event_id=? AND revision=? AND "
            "status='open'",
            (pid, eid, revision),
        )
        if not proposal or member.id != leader(event):
            raise UserError("Предложение уже рассмотрено или адресовано другому организатору.")
    elif (
        not assigned_member(event, member)
        or member.id == leader(event)
        or not await fetch_one(
            conn,
            "SELECT 1 FROM meeting_invitees WHERE event_id=? AND revision=? AND user_id=?",
            (eid, revision, member.id),
        )
    ):
        raise UserError("Ты больше не в списке приглашённых.")
    return event, session, proposal


async def respond(db, guild, eid, revision, member, action, pid=0, starts=None):
    async with db.transaction() as conn:
        event, session, proposal = await access(conn, eid, revision, member, pid)
        if action == "yes" and not pid:
            result = await conn.execute(
                "INSERT INTO meeting_answers VALUES(?,?,?) ON CONFLICT(event_id,user_id) DO "
                "UPDATE SET revision=excluded.revision WHERE revision!=excluded.revision",
                (eid, member.id, revision),
            )
            await conn.execute(
                "UPDATE meeting_proposals SET status='withdrawn' WHERE event_id=? "
                "AND revision=? AND user_id=? AND status='open'",
                (eid, revision, member.id),
            )
            if result.rowcount:
                await audit(conn, eid, member.id, "meet.confirm", {"revision": revision})
            return "Участие подтверждено."
        if action == "keep" and proposal:
            await conn.execute("UPDATE meeting_proposals SET status='declined' WHERE id=?", (pid,))
            info = dict(source="meeting", id=eid, revision=revision, kind="kept", proposal=pid)
            await store_delivery(
                conn,
                f"auto-adm:meet:{eid}:{revision}:kept:{pid}",
                session["actor_id"],
                [("dm", proposal["user_id"], info)],
                scheduled=True,
            )
            await audit(conn, eid, member.id, "meet.keep", {"proposal": pid})
            return "Текущее время сохранено."
        if action == "accept" and proposal:
            starts = proposal["starts"]
        elif action != "suggest":
            raise UserError("Действие недоступно.")
        if not starts or starts <= time.time() or starts == event["starts"]:
            raise UserError("Выбери другое время в будущем.")
        if proposal:
            await conn.execute("UPDATE meeting_proposals SET status='accepted' WHERE id=?", (pid,))
            await conn.execute(
                "UPDATE events SET starts=?,ends=? WHERE id=?",
                (starts, starts + event["ends"] - event["starts"], eid),
            )
            await audit(
                conn,
                eid,
                member.id,
                "meet.reschedule",
                {"was": event["starts"], "now": starts, "proposal": pid},
            )
            return "Время изменено. Приглашённые получат новый запрос на подтверждение."
        existing = await fetch_one(
            conn,
            "SELECT id FROM meeting_proposals WHERE event_id=? AND revision=? AND user_id=? "
            "AND starts=?",
            (eid, revision, member.id, starts),
        )
        if existing:
            return "Это предложение уже записано."
        await conn.execute(
            "UPDATE meeting_proposals SET status='replaced' WHERE event_id=? AND revision=? "
            "AND user_id=? AND status='open'",
            (eid, revision, member.id),
        )
        cur = await conn.execute(
            "INSERT INTO meeting_proposals(event_id,revision,user_id,starts) VALUES(?,?,?,?)",
            (eid, revision, member.id, starts),
        )
        await conn.execute(
            "DELETE FROM meeting_answers WHERE event_id=? AND user_id=?", (eid, member.id)
        )
        await enqueue(conn, guild, event, session, "proposal", proposal=cur.lastrowid)
        await audit(conn, eid, member.id, "meet.propose", {"starts": starts})
        return "Предложение отправлено организатору."


LABELS = {
    "yes": "Подтвердить участие",
    "suggest": "Предложить другое время",
    "accept": "Принять перенос",
    "keep": "Оставить текущее время",
}


class MeetingButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"meet:(?P<eid>[0-9]+):(?P<rev>[0-9]+):(?P<pid>[0-9]+):(?P<uid>[0-9]+):(?P<action>yes|suggest|accept|keep)",
):
    def __init__(self, eid, rev, pid, uid, action):
        super().__init__(
            discord.ui.Button(
                label="Назначить своё время" if pid and action == "suggest" else LABELS[action],
                style=discord.ButtonStyle.primary
                if action in ("yes", "accept")
                else discord.ButtonStyle.secondary,
                custom_id=f"meet:{eid}:{rev}:{pid}:{uid}:{action}",
            )
        )
        self.eid, self.rev, self.pid, self.uid, self.action = eid, rev, pid, uid, action

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(*(int(match[k]) for k in ("eid", "rev", "pid", "uid")), match["action"])

    async def identity(self, interaction):
        if interaction.guild_id is not None or interaction.user.id != self.uid:
            raise UserError("Открой своё приглашение в ЛС.")
        bot = interaction.client
        guild = bot.get_guild(bot.config.guild_id)
        member = await verified_member(guild, self.uid) if guild else None
        if not member:
            raise UserError("Приглашение недоступно.")
        return bot, guild, member

    async def callback(self, interaction):
        try:
            if self.action == "suggest":
                bot, _, member = await self.identity(interaction)
                async with bot.db.transaction() as conn:
                    await access(conn, self.eid, self.rev, member, self.pid)
                await interaction.response.send_modal(NewTime(self))
            else:
                await self.submit(interaction)
        except Exception as exc:
            await error_reply(interaction, exc)

    async def submit(self, interaction, starts=None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot, guild, member = await self.identity(interaction)
        reply = await respond(
            bot.db, guild, self.eid, self.rev, member, self.action, self.pid, starts
        )
        await clear_dm_actions(interaction)
        await interaction.followup.send(dm_text(reply), ephemeral=True)


class NewTime(discord.ui.Modal, title="Другое время мита"):
    def __init__(self, button):
        super().__init__(timeout=300)
        self.button = button
        self.date = discord.ui.TextInput(placeholder="20.12 19:00", max_length=40)
        self.add_item(
            discord.ui.Label(text="Дата и время по часовому поясу сервера", component=self.date)
        )

    async def on_submit(self, interaction):
        await self.button.submit(
            interaction, parse_event_datetime(str(self.date), interaction.client.config.timezone)
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


async def complete_meeting(bot, guild, eid, actor, revision, summary):
    summary = clean_entry(summary, 1800, "Итоги мита")
    async with bot.db.transaction() as conn:
        event = await fetch_one(conn, f"SELECT {EVENT_FIELDS} FROM events e WHERE id=?", (eid,))
        if (
            not event
            or event["archived"]
            or entry_kind(event) != "meet"
            or event["project"]
            or event["state"] in ("done", "canceled")
            or event["meeting_revision"] != revision
        ):
            raise UserError("Мит закрыт или изменился. Открой карточку заново.")
        await require_tasks_complete(conn, eid)
        participants = set(audience_ids(guild, event))
        if leader(event):
            participants.add(leader(event))
        await conn.execute(
            "INSERT INTO meeting_minutes VALUES(?,?,?) ON CONFLICT(event_id) DO UPDATE "
            "SET revision=excluded.revision,summary=excluded.summary",
            (eid, revision, summary),
        )
        if participants:
            data = {"source": "meeting", "id": eid, "kind": "minutes", "revision": revision}
            await store_delivery(
                conn,
                f"auto-adm:meet:{eid}:{revision}:minutes",
                actor,
                [("dm", uid, data) for uid in sorted(participants)],
                scheduled=True,
            )
        await conn.execute("UPDATE events SET state='done' WHERE id=?", (eid,))
        await audit(
            conn,
            eid,
            actor,
            "meet.complete",
            {"state": {"was": event["state"], "now": "done"}, "recipients": len(participants)},
        )
        return len(participants)


class MeetingMinutesForm(discord.ui.Modal, title="Завершить мит"):
    summary = discord.ui.TextInput(
        label="Итоги мита",
        style=discord.TextStyle.paragraph,
        max_length=1800,
        placeholder="Решения и следующие шаги. Итоги получат участники мита в ЛС.",
    )

    def __init__(self, card, event):
        super().__init__(timeout=600)
        self.card, self.revision = card, event["meeting_revision"]

    async def on_submit(self, interaction):
        card = self.card
        require_organizer(card.bot, interaction, user_id=card.user_id)
        await interaction.response.defer()
        count = await complete_meeting(
            card.bot,
            interaction.guild,
            card.event_id,
            card.user_id,
            self.revision,
            str(self.summary),
        )
        await interaction.edit_original_response(embed=await card.render(), view=card)
        await interaction.followup.send(
            f"Мит завершён. Итоги в очереди · {count} ЛС.", ephemeral=True
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


async def minutes_delivery(bot, data, member):
    if not member:
        return None
    event = await bot.planner.event(data["id"])
    if (
        not event
        or entry_kind(event) != "meet"
        or event["project"]
        or event["state"] != "done"
        or event["meeting_revision"] != data["revision"]
        or not (member.id == leader(event) or assigned_member(event, member))
    ):
        return None
    row = await bot.db.one(
        "SELECT summary FROM meeting_minutes WHERE event_id=? AND revision=?",
        (event["id"], data["revision"]),
    )
    if not row:
        return None
    return (
        member,
        dm_text("📋 Итоги мита"),
        {
            "embed": discord.Embed(title=f"Итоги · {event['title']}", description=row["summary"]),
            "allowed_mentions": discord.AllowedMentions.none(),
        },
    )


async def delivery(bot, guild, data, member, channel):
    if data["kind"] == "minutes":
        return await minutes_delivery(bot, data, member)
    eid, rev, pid, kind = data["id"], data["revision"], data["proposal"], data["kind"]
    async with bot.db.transaction() as conn:
        event = await current(conn, eid, rev)
        session = await fetch_one(conn, "SELECT * FROM meeting_sessions WHERE event_id=?", (eid,))
        if (
            not session
            or (kind != "reminder" and event["starts"] <= time.time())
            or (kind == "reminder" and event["starts"] < time.time() - 900)
        ):
            return None
        title = escaped(event["title"])
        body = f"Мит · **{title}**\nНачало · <t:{event['starts']}:F>"
        if channel:
            if channel.id != session["channel_id"] or (
                event["side"] == "ADM" and not staff_channel(guild, channel)
            ):
                return None
            return (
                channel,
                body,
                {
                    "allowed_mentions": discord.AllowedMentions.none(),
                    "embed": meeting_notice(event),
                },
            )
        if not member:
            return None
        if kind == "kept":
            original = await fetch_one(
                conn,
                "SELECT user_id FROM meeting_proposals WHERE id=? "
                "AND event_id=? AND revision=? AND status='declined'",
                (pid, eid, rev),
            )
            if (
                not original
                or original["user_id"] != member.id
                or not assigned_member(event, member)
            ):
                return None
            body += "\nОрганизатор оставил текущее время."
            pid = 0
        elif kind == "reminder":
            if not assigned_member(event, member) or await fetch_one(
                conn,
                "SELECT 1 FROM muted_planner_reminders WHERE event_id=? AND user_id=?",
                (eid, member.id),
            ):
                return None
        else:
            _, _, proposal = await access(conn, eid, rev, member, pid)
            if proposal:
                body += f"\n<@{proposal['user_id']}> предлагает <t:{proposal['starts']}:F>."
    if kind == "reminder":
        from .community_ui import entry_view

        view = entry_view(eid, ("mute_reminders", "Отключить напоминания"))
        body = "🔔 " + body
    else:
        view = discord.ui.View(timeout=None)
        for action in ("accept", "keep", "suggest") if pid else ("yes", "suggest"):
            view.add_item(MeetingButton(eid, rev, pid, member.id, action))
    return (
        member,
        dm_text(body),
        {
            "allowed_mentions": discord.AllowedMentions.none(),
            "view": view,
            "embed": meeting_notice(event),
        },
    )


class InvitationPreview(SafeView):
    def __init__(self, card, event, ids):
        super().__init__(card.bot, card.user_id)
        from .setup_wizard import channel_select

        self.card, self.event, self.ids = card, event, ids
        self.channel = channel_select(
            [discord.ChannelType.text, discord.ChannelType.news], required=True
        )
        self.channel.placeholder = (
            "Закрытый канал ADM" if event["side"] == "ADM" else "Канал мита MEM"
        )
        self.channel.row = 0
        self.channel.callback = self.choose
        self.channel_id = None
        self.add_item(self.channel)
        add_back_button(self, card, label="Назад", row=1, close=True)
        self.send.disabled = True

    async def choose(self, interaction):
        if getattr(self, "_confirmation_id", None) is not None:
            raise UserError("Это подтверждение уже закрыто.")
        self.channel_id = selected_channel(self.channel)
        self.send.disabled = False
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Отправить приглашения", row=1, style=discord.ButtonStyle.primary)
    async def send(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        channel_id = self.channel_id
        if not channel_id:
            raise UserError("Сначала выбери канал мита.")
        if not await consume_confirmation(self, interaction):
            return
        await invite(
            self.bot,
            interaction.guild,
            interaction.user,
            self.event["id"],
            self.event["meeting_revision"],
            channel_id,
            self.ids,
        )
        await interaction.edit_original_response(embed=await self.card.render(), view=self.card)
        await interaction.followup.send("Приглашения поставлены в очередь.", ephemeral=True)


async def meeting_card(card, event):
    from .ui import EventActions, EventPeopleModal, TaskView, add_all_events_button

    eid, rev = event["id"], event["meeting_revision"]
    guild = card.bot.get_guild(card.bot.config.guild_id)
    ids = set(audience_ids(guild, event)) - {leader(event)} if guild else set()
    answers = await card.bot.db.rows(
        "SELECT user_id FROM meeting_answers WHERE event_id=? AND revision=?", (eid, rev)
    )
    previous = {
        r["user_id"]
        for r in await card.bot.db.rows(
            "SELECT user_id FROM meeting_invitees WHERE event_id=? AND revision=?", (eid, rev)
        )
    }
    missing = ids - previous
    if previous:
        ids &= previous
    confirmed = {row["user_id"] for row in answers} & ids
    proposed = await card.bot.db.rows(
        "SELECT user_id,starts FROM meeting_proposals WHERE event_id=? AND revision=? AND "
        "status='open' ORDER BY id DESC",
        (eid, rev),
    )
    embed = discord.Embed(title=f"Мит #{eid} · {event['title']}"[:256], color=0xA878FF)
    date = f"<t:{event['starts']}:F>" if event["starts"] else "Назначь дату и время"
    lead = f"<@{leader(event)}>" if leader(event) else "Выбери организатора"
    embed.description = (
        f"**{event['side']} · {display_groups(event)} · {EVENT_STATES[event['state']]}**"
        f"\n{date}\nОрганизатор · {lead}"
    )
    if event["description"]:
        embed.description += "\n" + escaped(event["description"])[:900]

    if event["state"] == "done":
        minutes = await card.bot.db.one(
            "SELECT summary FROM meeting_minutes WHERE event_id=? AND revision=?",
            (eid, rev),
        )
        if minutes:
            embed.add_field(name="Итоги", value=escaped(minutes["summary"])[:1024], inline=False)
    pending = ids - confirmed - {p["user_id"] for p in proposed}
    pages = max(1, (max(len(confirmed), len(pending), len(proposed)) + 14) // 15)
    page = min(getattr(card, "roster_page", 0), pages - 1)
    window = slice(page * 15, page * 15 + 15)

    def tags(people):
        return " ".join(f"<@{uid}>" for uid in sorted(people)[window]) or "—"

    embed.add_field(
        name="Приглашённые люди и роли", value=display_people(event, limit=20), inline=False
    )
    embed.add_field(name=f"Подтвердили · {len(confirmed)}", value=tags(confirmed))
    embed.add_field(name=f"Без ответа · {len(pending)}", value=tags(pending))
    embed.add_field(
        name="Предложения переноса",
        value="\n".join(f"<@{p['user_id']}> · <t:{p['starts']}:F>" for p in proposed[window])
        or "Пока нет",
        inline=False,
    )
    card.clear_items()
    await add_event_stage(card, event, row=0)

    async def people(i):
        await i.response.send_modal(EventPeopleModal(card, event))

    async def invite_people(i):
        if not missing or not event["starts"] or not leader(event):
            raise UserError("Сначала укажи организатора, приглашённых и время мита.")
        preview = InvitationPreview(card, event, missing)
        await i.response.edit_message(
            embed=discord.Embed(
                title="Пригласить на мит?",
                description=f"{escaped(event['title'])} · <t:{event['starts']}:F>\n"
                f"Получат ЛС: {len(missing)}. Выбери канал для приглашения и напоминаний.",
            ),
            view=preview,
        )

    async def tasks(i):
        view = TaskView(card.bot, card.user_id, eid, return_to=card, tasks_only=True)
        await replace_view(i, view)

    async def actions(i):
        await replace_view(i, EventActions(card))

    for label, callback in (
        ("Состав", people),
        ("Пригласить", invite_people),
        ("Задачи", tasks),
        ("Действия мита", actions),
    ):
        button = discord.ui.Button(
            label=label,
            row=1,
            disabled=(
                event["state"] in ("done", "canceled")
                and callback in (people, invite_people)
                or callback == invite_people
                and bool(previous)
                and not missing
            ),
        )
        button.callback = callback
        card.add_item(button)
    if pages > 1:
        embed.set_footer(text=f"Ответы и предложения · {page + 1}/{pages}")
        for label, step in (("‹ Ответы", -1), ("Ответы ›", 1)):
            button = discord.ui.Button(label=label, row=3, disabled=not 0 <= page + step < pages)

            async def turn(i, delta=step):
                card.roster_page = page + delta
                await replace_view(i, card)

            button.callback = turn
            card.add_item(button)
    if card.return_to:
        add_back_button(card, card.return_to, label="Назад", row=2)
    else:
        add_all_events_button(card, row=2, kind="meet")
    return embed
