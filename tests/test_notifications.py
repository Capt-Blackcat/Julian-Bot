import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.community_ui import CommunityButton
from eventops.domain import UserError
from eventops.notifications import Notifier, save_group_reminder
from eventops.task_reminders import save_schedule

NOW = 2_000_000_000


@pytest.fixture
def notifications(db, planner):
    def channel(channel_id):
        return Mock(
            spec=discord.TextChannel,
            id=channel_id,
            type=discord.ChannelType.text,
            send=AsyncMock(),
            permissions_for=Mock(
                return_value=discord.Permissions(view_channel=True, send_messages=True)
            ),
        )

    channels = {channel_id: channel(channel_id) for channel_id in range(11, 16)}
    roles = {
        role_id: Mock(spec=discord.Role, id=role_id, mention=f"<@&{role_id}>", mentionable=True)
        for role_id in (6, 7)
    }
    people = {
        user_id: Mock(spec=discord.Member, id=user_id, mention=f"<@{user_id}>", bot=False)
        for user_id in (42, 43, 44)
    }
    guild = SimpleNamespace(
        id=1,
        me=object(),
        unavailable=False,
        get_channel=channels.get,
        get_role=roles.get,
        get_member=people.get,
    )
    bot = SimpleNamespace(
        db=db, planner=planner, config=SimpleNamespace(guild_id=1, event_role_id=6)
    )
    bot.get_guild = lambda _: guild
    return Notifier(bot), channels


async def test_reminders_use_separate_schedules_recipients_and_respect_task_toggle(
    notifications, db, planner
):
    notifier, channels = notifications
    due = NOW + 1440 * 60
    event = await planner.create_event(
        "Внутреннее событие", due, None, "Ивент", 43, 42, deadline=due, description="Описание"
    )
    task_id = await planner.add_task(
        event, "Задача @everyone", 43, None, None, 42, deadline=NOW + 2880 * 60
    )
    off = await planner.add_task(event, "Без пинга", 43, None, None, 42, deadline=due)
    await planner.set_task_reminders(off, 42, False)
    native = await planner.sync_native(
        dict(id=999, title="Ивент", starts=due, ends=due + 60, status="scheduled")
    )
    await db.write("INSERT INTO role_events(id,status,ends) VALUES(999,'scheduled',?)", (due + 60,))
    await db.write(
        "INSERT INTO event_announcements(native_id,event_id,channel_id,role_id,status)"
        " VALUES(999,?,11,7,'sent')",
        (native,),
    )
    await notifier.configure("internal", [1440], channel_id=12, role_id=7, user_id=44)
    await notifier.configure("event_deadline", [1440, 60], channel_id=13)
    await save_schedule(
        db,
        42,
        "custom",
        task_id=task_id,
        config={"offsets": [2880, 15], "channel_id": 14, "role_id": None, "user_id": None},
    )

    await notifier.process(now=NOW, native_ready=False)
    channels[11].send.assert_not_awaited()
    await notifier.process(now=NOW)
    await notifier.process(now=NOW + 1)
    for channel_id in (11, 12, 13, 14):
        channels[channel_id].send.assert_awaited_once()
    native_message = channels[11].send.await_args
    assert (
        "<@&6>" in native_message.args[0] and "discord.com/events/1/999" in native_message.args[0]
    )
    assert native_message.kwargs["allowed_mentions"].to_dict()["roles"] == [6]
    internal = channels[12].send.await_args.kwargs["allowed_mentions"].to_dict()
    assert internal["roles"] == [7] and internal["users"] == [44]
    task = channels[14].send.await_args
    assert task.kwargs["allowed_mentions"].to_dict()["users"] == [42, 43]
    assert "<@42> <@43>" in task.args[0] and "@everyone" not in task.args[0]

    await notifier.process(now=due - 3600)
    assert channels[11].send.await_count == channels[13].send.await_count == 2
    assert channels[14].send.await_count == 1
    await planner.change_task(task_id, 42, state="done")
    await planner.cancel_event(native, 42)
    await notifier.process(now=due - 900)
    assert channels[11].send.await_count == 2 and channels[14].send.await_count == 1
    with pytest.raises(UserError, match="всегда включены"):
        await notifier.disable("discord")


async def test_notifications_claim_once_and_retry_known_denials(notifications, db, planner):
    notifier, channels = notifications
    event = await planner.create_event(
        "Игра", NOW + 3600, None, "Ивент", 42, 42, description="Описание"
    )
    await db.write("UPDATE events SET discord_id=500 WHERE id=?", (event,))
    await db.write(
        "INSERT INTO event_announcements(native_id,event_id,channel_id,role_id) VALUES(500,?,11,7)",
        (event,),
    )
    channel = channels[11]
    channel.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions"
    )
    assert await notifier.post_announcement(500, now=NOW) == "pending"
    assert await notifier.post_announcement(500, now=NOW + 10) == "pending"
    channel.send.assert_awaited_once()

    channel.send.side_effect = None
    results = await asyncio.gather(
        notifier.post_announcement(500, now=NOW + 300),
        notifier.post_announcement(500, now=NOW + 300),
    )
    assert "sent" in results and channel.send.await_count == 2
    assert (await db.one("SELECT status FROM event_announcements"))["status"] == "sent"


async def test_group_event_reminders_override_defaults_without_duplicates(notifications, planner):
    notifier, channels = notifications
    guild = notifier.guild()
    actor = guild.get_member(42)
    a = await planner.group("Ивент")
    b = await planner.group("Дискорд")
    await notifier.configure("internal", [60], channel_id=11)
    for group in (a, b):
        await save_group_reminder(
            notifier.db,
            guild,
            actor,
            3,
            6,
            group["id"],
            "internal",
            channel_id=12,
            offsets=[60],
            role_id=7,
        )
    grouped = await planner.create_event(
        "Событие с настройкой",
        NOW + 3600,
        None,
        "Ивент",
        42,
        42,
        description="Описание",
    )
    await planner.change_event_groups(grouped, 42, add=[b["id"]])
    other = await planner.add_group("Другая группа", "MEM", actor=42)
    await planner.create_event(
        "Общее правило",
        NOW + 3600,
        None,
        None,
        42,
        42,
        group_id=other["id"],
        description="Описание",
    )
    await notifier.process(now=NOW)
    await notifier.process(now=NOW + 1)
    channels[11].send.assert_awaited_once()
    channels[12].send.assert_awaited_once()
    assert "Общее правило" in channels[11].send.await_args.args[0]
    assert "Событие с настройкой" in channels[12].send.await_args.args[0]
    assert channels[12].send.await_args.kwargs["allowed_mentions"].to_dict()["roles"] == [7]
    adm = await planner.add_group("Закрытая группа", "ADM", actor=42)
    guild.default_role = SimpleNamespace(id=guild.id)
    await save_group_reminder(
        notifier.db, guild, actor, 3, 6, adm["id"], "internal", channel_id=12, offsets=[60]
    )
    await planner.create_event(
        "Закрытая подготовка",
        NOW + 3600,
        None,
        None,
        42,
        42,
        group_id=adm["id"],
        description="Только организаторам",
    )
    notifier.bot.config.organizer_role_id = 3
    await notifier.process(now=NOW)
    public = channels[12].send.await_args.args[0]
    assert "Закрытая подготовка" not in public and str(NOW + 3600) in public
    assert channels[12].send.await_count == 2


@pytest.mark.parametrize("kind", ["internal", "discord"])
async def test_delivery_modes_recheck_role_and_suppress_only_one_event_dm(
    notifications, db, planner, kind
):
    notifier, channels = notifications
    guild = notifier.guild()
    audience = guild.get_role(7)
    people = [guild.get_member(i) for i in (42, 43, 44)]
    for member in people:
        member.roles = [audience]
        member.send = AsyncMock()
    audience.members = people
    # The gateway still has the old role for 43; the authoritative member no longer does.
    current_43 = Mock(spec=discord.Member, id=43, bot=False, roles=[], send=AsyncMock())
    guild.fetch_member = AsyncMock(
        side_effect=lambda uid: current_43 if uid == 43 else guild.get_member(uid)
    )
    due = NOW + 3600
    group = (await planner.group("Ивент"))["id"]
    if kind == "discord":
        eid = await planner.sync_native(
            dict(id=991, title="Встреча", starts=due, ends=due + 300, status="scheduled")
        )
        await db.write("INSERT INTO role_events VALUES(991,'scheduled',?)", (due + 300,))
        for uid in (42, 43):
            await db.write("INSERT INTO interests(event_id,user_id) VALUES(991,?)", (uid,))
    else:
        eid = await planner.create_event(
            "Встреча", due, None, "Ивент", 42, 42, description="Подготовка"
        )
    notifier.bot.config.event_role_id = None

    async def rule(personal):
        await save_group_reminder(
            db,
            guild,
            people[0],
            3,
            None,
            group,
            kind,
            channel_id=11,
            offsets=[60, 30, 15, 0],
            role_id=7 if personal else None,
            send_dm=personal,
        )

    await rule(False)
    await notifier.process(now=NOW)
    channels[11].send.assert_awaited_once()
    assert not channels[11].send.await_args.kwargs["allowed_mentions"].to_dict().get("roles")
    guild.fetch_member.assert_not_awaited()
    for member in people:
        member.send.assert_not_awaited()
    await rule(True)
    await notifier.process(now=due - 1800)
    await notifier.process(now=due - 1800)
    people[0].send.assert_awaited_once()
    current_43.send.assert_not_awaited()
    assert people[2].send.await_count == (0 if kind == "discord" else 1)
    view = people[0].send.await_args.kwargs["view"]
    assert view.children[0].custom_id == f"julian:community:mute_reminders:{eid}"
    click = SimpleNamespace(
        guild_id=None,
        user=people[0],
        client=notifier.bot,
        response=SimpleNamespace(edit_message=AsyncMock()),
    )
    await CommunityButton(view.children[0], "mute_reminders", eid).open_entry(click)
    await Notifier(notifier.bot).process(now=due - 900)
    people[0].send.assert_awaited_once()
    assert channels[11].send.await_count == 3
    assert people[2].send.await_count == (0 if kind == "discord" else 2)
    if kind == "discord":
        assert await db.one("SELECT 1 FROM interests WHERE event_id=991 AND user_id=42")

    restored_view = click.response.edit_message.await_args.kwargs["view"]
    assert restored_view.children[0].custom_id == f"julian:community:unmute_reminders:{eid}"
    if kind == "discord":
        await db.write("INSERT INTO muted_event_reminders VALUES(991,42)")
        await db.write("UPDATE role_events SET status='active' WHERE id=991")
    await restored_view.children[0].open_entry(click)
    await restored_view.children[0].open_entry(click)
    if kind == "discord":
        legacy = CommunityButton(view.children[0].item, "mute_event", 991)
        await legacy.open_entry(click)
        await db.write("INSERT INTO muted_planner_reminders VALUES(?,42)", (eid,))
        await db.write("INSERT INTO muted_event_reminders VALUES(991,44)")
        await click.response.edit_message.await_args.kwargs["view"].children[0].open_entry(click)
        assert not await notifier.event_muted(eid, 991, 42)
        assert await notifier.event_muted(eid, 991, 44)
    await db.write("UPDATE events SET state='live' WHERE id=?", (eid,))
    await Notifier(notifier.bot).process(now=due + 3)
    await Notifier(notifier.bot).process(now=due + 33)
    assert people[0].send.await_count == 2
    assert "Событие началось" in people[0].send.await_args.args[0]
    assert channels[11].send.await_count == 4


async def test_zero_only_rule_skips_early_and_stale_events(notifications, planner):
    notifier, channels = notifications
    for name, starts in (("Давнее", NOW - 3600), ("Начало", NOW)):
        await planner.create_event(name, starts, None, "Ивент", 42, 42, description="Встреча")
    await notifier.configure("internal", [0], channel_id=11)
    await notifier.process(now=NOW - 1)
    channels[11].send.assert_not_awaited()
    await notifier.process(now=NOW)
    channels[11].send.assert_awaited_once()
    assert "Начало" in channels[11].send.await_args.args[0]


@pytest.fixture
async def adm_env(notifications, planner):
    notifier, channels = notifications
    bot = notifier.bot
    bot.planner = planner
    guild = notifier.guild()
    guild.owner_id = 99
    guild.default_role = SimpleNamespace(id=1)
    bot.config.organizer_role_id = 3
    guild.fetch_member = AsyncMock(side_effect=guild.get_member)
    role = guild.get_role(7)
    staff = SimpleNamespace(id=3)
    actor, first, second = [guild.get_member(i) for i in (42, 43, 44)]
    for member in [actor, first, second]:
        member.send = AsyncMock()
    actor.roles = [staff]
    first.roles = [role, staff]
    second.roles = [role]
    role.members = [first, second, second, SimpleNamespace(id=66, bot=True)]
    channels[11].permissions_for.side_effect = lambda m: discord.Permissions(
        view_channel=m is not guild.default_role, send_messages=True
    )
    await planner.add_group("Команда", "ADM", actor=42)
    event = await planner.create_event(
        "Внутренний сбор", None, None, "Команда", 42, 42, description="Подготовка"
    )
    rule = dict(
        kind="event", subject_id=event, actor_id=42, channel_id=11, role_id=7, days=2, revision=900
    )
    return notifier, guild, channels, actor, first, second, rule


async def test_adm_role_repeats_recheck_members_mutes_and_approval(adm_env, db, planner):
    from eventops.adm_notices import DAY, save, settings
    from eventops.deliveries import process_delivery

    notifier, guild, channels, actor, first, second, rule = adm_env
    bot = notifier.bot
    event = rule["subject_id"]
    await save(bot, guild, actor, rule, None, "now", now=NOW)
    with pytest.raises(UserError):
        await save(bot, guild, actor, rule, None, "now", now=NOW)
    await process_delivery(bot)
    channel = channels[11]
    channel.send.assert_awaited_once()
    content = channel.send.await_args.args[0]
    assert "<@&7>" in content and "<@42>" not in content and "Внутренний сбор" in content
    assert channel.send.await_args.kwargs["allowed_mentions"].to_dict()["roles"] == [7]
    assert "Внутренний сбор" in first.send.await_args.args[0]
    assert "Внутренний сбор" not in second.send.await_args.args[0]
    actor.send.assert_not_awaited()
    assert (await planner.event(event))["assignees"] == "42"
    await notifier.process(now=NOW + DAY)
    await process_delivery(bot)
    assert channel.send.await_count == 1
    await db.write("INSERT INTO muted_planner_reminders VALUES(?,?)", (event, 43))
    await asyncio.gather(
        notifier.process(now=NOW + 2 * DAY), Notifier(bot).process(now=NOW + 2 * DAY)
    )
    second.roles = []
    await process_delivery(bot)
    assert channel.send.await_count == 2
    first.send.assert_awaited_once()
    second.send.assert_awaited_once()
    second.roles = [guild.get_role(7)]
    await Notifier(bot).process(now=NOW + 9 * DAY)
    assert (await settings(db, "event", event))["next_at"] == NOW + 10 * DAY
    actor.roles = []
    await process_delivery(bot)
    assert channel.send.await_count == 2
    actor.roles = [SimpleNamespace(id=3)]
    await notifier.process(now=NOW + 10 * DAY)
    await planner.cancel_event(event, actor.id)
    await process_delivery(bot)
    assert channel.send.await_count == 2
    assert not await settings(db, "event", event)


async def test_adm_task_repeats_follow_assignments_and_stop_on_close(adm_env, db, planner):
    from eventops.adm_notices import DAY, interval, save, settings
    from eventops.deliveries import process_delivery

    notifier, guild, channels, actor, first, second, rule = adm_env
    bot = notifier.bot
    tid = await planner.add_task(rule["subject_id"], "Задача", 43, None, None, 42)
    rule.update(kind="task", subject_id=tid, role_id=None, days=interval("1 неделя"))
    assert rule["days"] == 7 and interval("2 дня") == 2
    for value in ("0", "500 дней", "1 час"):
        with pytest.raises(UserError):
            interval(value)
    with pytest.raises(UserError):
        await save(bot, guild, actor, rule | {"channel_id": 12}, None, "later", now=NOW)
    await save(bot, guild, actor, rule, None, "later", now=NOW)
    await planner.change_task(tid, 42, owner=44)
    await notifier.process(now=NOW + 7 * DAY)
    await process_delivery(bot)
    first.send.assert_not_awaited()
    second.send.assert_awaited_once()
    assert "view" in second.send.await_args.kwargs
    assert "<@44>" in channels[11].send.await_args.args[0]
    await notifier.process(now=NOW + 14 * DAY)
    await planner.change_task(tid, 42, state="completed")
    await process_delivery(bot)
    assert not await settings(db, "task", tid)
    channels[11].send.assert_awaited_once()


async def test_adm_route_replaces_default_audience_and_respects_disable(adm_env, planner, eid):
    from eventops.adm_notices import save, settings
    from eventops.deliveries import process_delivery

    notifier, guild, channels, actor, first, second, rule = adm_env
    bot = notifier.bot
    for bad in ({"subject_id": eid}, {"role_id": guild.id}, {"actor_id": 44}):
        with pytest.raises(UserError):
            await save(bot, guild, actor, rule | bad, None, "now", now=NOW)
    await planner.edit_event(rule["subject_id"], 42, starts=NOW + 3600)
    await notifier.configure("internal", [60, 30], channel_id=11, user_id=42)
    rule.update(days=0, channel_id=12)
    await save(bot, guild, actor, rule, None, "later", now=NOW)
    await notifier.process(now=NOW)
    await notifier.process(now=NOW + 30)
    await process_delivery(bot)
    channels[11].send.assert_not_awaited()
    channels[12].send.assert_awaited_once()
    assert "Внутренний сбор" not in channels[12].send.await_args.args[0]
    first.send.assert_awaited_once()
    second.send.assert_awaited_once()
    await notifier.process(now=NOW + 1800)
    await save(bot, guild, actor, rule, 900, "off", now=NOW + 1801)
    assert not await settings(bot.db, "event", rule["subject_id"])
    await process_delivery(bot)
    first.send.assert_awaited_once()


async def test_adm_card_preview_and_revoke(adm_env, db, planner, eid):
    from zoneinfo import ZoneInfo

    from eventops.ui import EventActions, TaskSettings, TaskView

    notifier, guild, channels, actor, first, second, rule = adm_env
    bot = notifier.bot
    bot.config.timezone = ZoneInfo("UTC")
    event = rule["subject_id"]
    i = SimpleNamespace(
        guild=guild,
        guild_id=guild.id,
        user=actor,
        id=365,
        response=SimpleNamespace(
            defer=AsyncMock(), send_modal=AsyncMock(), edit_message=AsyncMock()
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    public = EventActions(TaskView(bot, actor.id, eid))
    await public.render()
    assert not any(getattr(c, "label", "") == "Роль и повторы" for c in public.children)
    task = await planner.add_task(event, "Задача", 43, None, None, 42)
    for card, label in [
        (TaskSettings(bot, actor.id, task), "Периодические напоминания"),
        (EventActions(TaskView(bot, actor.id, event)), "Роль и повторы"),
    ]:
        await card.render()
        assert len(card.to_components()) <= 5
        await next(c for c in card.children if getattr(c, "label", "") == label).callback(i)
        form = i.response.send_modal.await_args.args[0]
        assert len(form.to_dict()["components"]) == 5
    form.mode._values = ["now"]
    form.period._value = "2 дня"
    form.channel._values = [channels[11]]
    form.role._values = [guild.get_role(7)]
    await form.on_submit(i)
    preview = i.response.edit_message.await_args.kwargs
    assert "<@&7>" in preview["embed"].description
    assert not await db.rows("SELECT * FROM deliveries")
    confirm = preview["view"]
    previous = actor.roles
    actor.roles = []
    with pytest.raises(UserError):
        await confirm.confirm.callback(i)
    actor.roles = previous
    await confirm.confirm.callback(i)
    assert len(await db.rows("SELECT * FROM deliveries")) == 3
    assert "следующий повтор" in str((await card.render()).to_dict())
    with pytest.raises(UserError):
        await confirm.confirm.callback(i)


async def test_project_repeat_sends_open_tasks_to_channel_and_current_owners(adm_env, db, planner):
    from zoneinfo import ZoneInfo

    from eventops.adm_notices import DAY, run_due, save, settings
    from eventops.deliveries import process_delivery
    from eventops.ui import EventActions, TaskView

    notifier, guild, channels, actor, first, second, rule = adm_env
    bot = notifier.bot
    bot.config.timezone = ZoneInfo("UTC")
    project = await planner.create_event(
        "Проект",
        None,
        None,
        "Команда",
        actor.id,
        actor.id,
        description="Общая цель",
        project=True,
    )
    task = await planner.add_task(project, "Открытая задача", first.id, None, None, actor.id)
    closed = await planner.add_task(project, "Архивная строка", first.id, None, None, actor.id)
    await planner.change_task(closed, actor.id, state="completed")
    view = EventActions(TaskView(bot, actor.id, project))
    await view.render()
    control = next(
        button
        for button in view.children
        if getattr(button, "label", "") == "Периодические напоминания"
    )
    click = SimpleNamespace(guild=guild, guild_id=guild.id, user=actor, response=AsyncMock())
    await control.callback(click)
    assert click.response.send_modal.await_args.args[0].title == "Периодические напоминания проекта"

    rule.update(subject_id=project, role_id=None)
    with pytest.raises(UserError, match="закрытый"):
        await save(bot, guild, actor, rule | {"channel_id": 12}, None, "later", now=NOW)
    await save(bot, guild, actor, rule, None, "later", now=NOW)
    await planner.change_task(task, actor.id, owner=second.id)
    await run_due(db, guild, NOW + 2 * DAY - 1)
    assert not await db.rows("SELECT id FROM deliveries")
    await asyncio.gather(run_due(db, guild, NOW + 2 * DAY), run_due(db, guild, NOW + 2 * DAY))
    await process_delivery(bot)
    channels[11].send.assert_awaited_once()
    first.send.assert_not_awaited()
    actor.send.assert_not_awaited()
    second.send.assert_awaited_once()
    assert "Открытая задача" in second.send.await_args.args[0]
    assert "Архивная строка" not in second.send.await_args.args[0]
    assert "<@44>" in channels[11].send.await_args.args[0]
    await run_due(db, guild, NOW + 4 * DAY)
    await planner.edit_event(project, actor.id, state="canceled")
    await process_delivery(bot)
    assert not await settings(db, "event", project)
    second.send.assert_awaited_once()
    channels[11].send.assert_awaited_once()


async def test_delayed_dm_only_once(adm_env, db):
    from eventops.adm_notices import run_due, save

    notifier, guild, _, actor, first, second, rule = adm_env
    rule.update(channel_id=None, days=0, delay_minutes=90)
    await save(notifier.bot, guild, actor, rule, None, "later", now=NOW)
    await run_due(db, guild, NOW + 5399)
    assert not await db.rows("SELECT id FROM deliveries")
    await run_due(db, guild, NOW + 5400)
    await run_due(db, guild, NOW + 5500)
    assert {(r["kind"], r["target"]) for r in await db.rows("SELECT * FROM deliveries")} == {
        ("dm", first.id),
        ("dm", second.id),
    }


async def test_late_subscription_filters_confirmation_and_dm_but_preserves_channel(
    notifications, db, planner
):
    notifier, channels = notifications
    guild = notifier.guild()
    member = guild.get_member(42)
    member.roles = [guild.get_role(6)]
    member.send = AsyncMock()
    guild.fetch_member = AsyncMock(return_value=member)
    due = NOW + 6 * 3600
    eid = await planner.sync_native(
        dict(id=900, title="Встреча", starts=due, ends=due + 300, status="scheduled")
    )
    await db.write("INSERT INTO role_events VALUES(900,'scheduled',?)", (due + 300,))
    await db.write("INSERT INTO interests VALUES(900,42,?)", (NOW,))
    await planner.set_event_reminders(eid, 42, [1440, 180, 120, 0])
    await notifier.configure("discord", [15], channel_id=11, role_id=6, send_dm=True)
    assert await notifier.subscription_offsets(900, now=NOW, member=member) == [0, 120]
    await notifier.process(now=NOW)
    await notifier.process(now=due - 180 * 60)
    member.send.assert_not_awaited()
    assert channels[11].send.await_count == 2
    await notifier.process(now=due - 120 * 60)
    await Notifier(notifier.bot).process(now=due - 120 * 60 + 1)
    member.send.assert_awaited_once()


async def test_publication_role_only_delegates_visible_announcement_channels(notifications, db):
    from eventops.notifications import destination, publication_destination

    notifier, channels = notifications
    bot = notifier.bot
    guild = bot.get_guild(1)
    actor = SimpleNamespace(roles=[guild.get_role(7)])
    channel = channels[11]
    channel.type = discord.ChannelType.news
    channel.permissions_for.side_effect = lambda member: discord.Permissions(
        view_channel=True, send_messages=member is guild.me
    )

    with pytest.raises(UserError):
        await publication_destination(bot, guild, 11, actor=actor)
    await db.write("UPDATE instance SET publication_role_id=7 WHERE id=1")
    assert (await publication_destination(bot, guild, 11, actor=actor))[0] is channel
    with pytest.raises(UserError):
        destination(guild, 11, actor=actor)

    actor.roles = []
    with pytest.raises(UserError):
        await publication_destination(bot, guild, 11, actor=actor)
    actor.roles = [guild.get_role(7)]
    channel.type = discord.ChannelType.text
    with pytest.raises(UserError):
        await publication_destination(bot, guild, 11, actor=actor)
    channel.type = discord.ChannelType.news
    channel.permissions_for.side_effect = lambda member: discord.Permissions(
        view_channel=member is guild.me, send_messages=member is guild.me
    )
    with pytest.raises(UserError):
        await publication_destination(bot, guild, 11, actor=actor)
    channel.permissions_for.side_effect = lambda member: discord.Permissions(
        view_channel=True, send_messages=False
    )
    with pytest.raises(UserError):
        await publication_destination(bot, guild, 11, actor=actor)
    channel.permissions_for.side_effect = None
    await db.write("UPDATE instance SET publication_role_id=NULL WHERE id=1")
    assert (await publication_destination(bot, guild, 11, actor=actor))[0] is channel


async def test_failure_preview_after_final_announcement_attempt(notifications, db, planner):
    notifier, channels = notifications
    eid = await planner.create_event(
        "Встреча", NOW + 86400, None, "Ивент", 42, 42, description="Описание"
    )
    await db.write("UPDATE instance SET failure_channel=22")
    await db.write("UPDATE events SET discord_id=500 WHERE id=?", (eid,))
    await db.write(
        """INSERT INTO event_announcements(native_id,event_id,channel_id,role_id)
        VALUES(500,?,11,7)""",
        (eid,),
    )
    channels[11].send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions"
    )
    for attempt in range(4):
        assert await notifier.post_announcement(500, now=NOW + attempt * 3600) == "pending"
        assert not await db.one("SELECT 1 FROM failure_alerts")
    assert await notifier.post_announcement(500, now=NOW + 4 * 3600) == "failed"
    alert = await db.one("SELECT * FROM failure_alerts")
    assert alert["channel_id"] == 22 and "Встреча" in alert["body"]
    assert alert["body"] == channels[11].send.await_args.args[0]
