import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.domain import UserError
from eventops.notifications import Notifier, save_group_reminder
from eventops.task_reminders import save_schedule

NOW = 2_000_000_000


@pytest.fixture
def notifications(db):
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
    bot = SimpleNamespace(db=db, config=SimpleNamespace(guild_id=1, event_role_id=6))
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
    task_id = await planner.add_task(event, "Задача @everyone", 43, None, None, 42, deadline=due)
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
        config={"offsets": [1440, 15], "channel_id": 14, "role_id": None, "user_id": None},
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
    with pytest.raises(UserError, match="закрытый канал"):
        await save_group_reminder(
            notifier.db, guild, actor, 3, 6, adm["id"], "internal", channel_id=12, offsets=[60]
        )
