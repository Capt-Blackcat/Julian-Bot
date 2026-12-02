import asyncio
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.domain import Planner, UserError
from eventops.roles import RoleSync


class Role:
    def __init__(self, role_id, position):
        self.id, self.position = role_id, position
        self.managed = False
        self.permissions = SimpleNamespace(administrator=False, manage_roles=False)

    def is_default(self):
        return False

    def __ge__(self, other):
        return self.position >= other.position


class Member:
    def __init__(self, user_id, guild, has_role=False):
        self.id, self.guild = user_id, guild
        self.role_ids = {2} if has_role else set()
        self.calls = []
        self.bot = False
        self.fail = False

    @property
    def roles(self):
        return [self.guild.get_role(i) for i in self.role_ids]

    async def add_roles(self, role, *, reason):
        if self.fail:
            raise discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
            )
        self.role_ids.add(role.id)
        self.calls.append("add")

    async def remove_roles(self, role, *, reason):
        if self.fail:
            raise discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
            )
        self.role_ids.discard(role.id)
        self.calls.append("remove")


class NativeEvent:
    def __init__(self, event_id, users=(), *, status="scheduled", end=None):
        self.id, self.name, self.guild_id = event_id, f"Native {event_id}", 1
        self.description = None
        self.entity_type = discord.EntityType.external
        self.status = discord.EventStatus[status]
        self.start_time = datetime.fromtimestamp(int(time.time()) + 500, UTC)
        self.end_time = datetime.fromtimestamp(end, UTC) if end else None
        self.user_ids = list(users)
        self.fail = False
        self.on_users = None

    async def users(self, *, limit):
        assert limit is None  # Every page must be fetched.
        if self.on_users:
            self.on_users()
        if self.fail:
            raise discord.HTTPException(
                SimpleNamespace(status=503, reason="Unavailable"), "Try again"
            )
        for user_id in self.user_ids:
            yield SimpleNamespace(id=user_id, bot=False)

    async def edit(self, *, status, reason):
        self.status = status
        return self


class Guild:
    def __init__(self, events):
        self.id = 1
        self.unavailable = False
        self.events = events
        self.members = {}
        self.roles = {2: Role(2, 1), 3: Role(3, 3)}
        self.me = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_roles=True), top_role=Role(5, 10)
        )
        self.fail_members = False

    def get_role(self, role_id):
        return self.roles.get(role_id)

    async def fetch_scheduled_events(self):
        return self.events

    async def fetch_scheduled_event(self, event_id, *, with_counts):
        return next(event for event in self.events if event.id == event_id)

    async def fetch_member(self, user_id):
        if user_id not in self.members:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not found"), "Unknown member"
            )
        return self.members[user_id]

    async def fetch_members(self, *, limit):
        assert limit is None
        if self.fail_members:
            raise discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"), "Members unavailable"
            )
        for member in list(self.members.values()):
            yield member

    def member(self, user_id=42, has_role=False):
        member = Member(user_id, self, has_role)
        self.members[user_id] = member
        return member


def sync_for(db, guild):
    bot = SimpleNamespace(
        db=db,
        planner=Planner(db),
        config=SimpleNamespace(guild_id=1, event_role_id=2, organizer_role_id=3),
        get_guild=lambda _: guild,
    )
    return RoleSync(bot)


async def test_duplicate_gateway_events_are_idempotent(db):
    event = NativeEvent(100)
    guild = Guild([event])
    member = guild.member()
    sync = sync_for(db, guild)
    assert await sync.reconcile()
    await sync.delta(event, member.id, True)
    await sync.delta(event, member.id, True)
    assert member.calls == ["add"]
    await sync.delta(event, member.id, False)
    await sync.delta(event, member.id, False)
    assert member.calls == ["add", "remove"]


async def test_two_subscriptions_keep_shared_role(db):
    first, second = NativeEvent(100, [42]), NativeEvent(101, [42])
    guild = Guild([first, second])
    member = guild.member()
    sync = sync_for(db, guild)
    assert await sync.reconcile()
    await sync.delta(first, 42, False)
    assert member.role_ids == {2}
    await sync.delta(second, 42, False)
    assert not member.role_ids


@pytest.mark.parametrize("status", ["completed", "canceled"])
async def test_end_or_cancel_removes_only_final_subscription(db, status):
    event = NativeEvent(100, [42])
    guild = Guild([event])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    event.status = discord.EventStatus[status]
    await sync.event_changed(event)
    assert not member.role_ids
    assert not await db.rows("SELECT * FROM interests")


async def test_event_deletion(db):
    event = NativeEvent(100, [42])
    guild = Guild([event])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    await sync.event_changed(event, deleted=True)
    assert not member.role_ids


async def test_native_completion_checks_roster_and_never_penalizes_blocked_people(db):
    live = NativeEvent(100, [42, 43, 44], status="active")
    upcoming = NativeEvent(101, [43])
    guild = Guild([live, upcoming])
    player, also_interested, blocked = (guild.member(i) for i in (42, 43, 44))
    sync = sync_for(db, guild)
    await sync.attendance.reset(blocked.id, 1, 14, "Действующее ограничение")
    await sync.reconcile()
    assert player.role_ids == also_interested.role_ids == {2}
    assert not blocked.role_ids
    event_id = (await db.one("SELECT id FROM events WHERE discord_id=100"))["id"]
    _, roster = await sync.preview_attendance(event_id)
    assert roster == {player.id, also_interested.id}
    with pytest.raises(UserError, match="Список записи изменился"):
        await sync.complete_with_attendance(event_id, 1, {42}, set(), set())
    assert live.status == discord.EventStatus.active
    assert await sync.complete_with_attendance(event_id, 1, roster, {42}, set()) == (1, 1)
    assert live.status == discord.EventStatus.completed
    assert not player.role_ids and also_interested.role_ids == {2}
    assert not await db.one("SELECT 1 FROM attendance WHERE user_id=44")
    await sync.event_changed(live, deleted=True)
    assert (await sync.bot.planner.event(event_id))["state"] == "done"
    assert len(await db.rows("SELECT 1 FROM jobs WHERE kind='review_setup'")) == 1


async def test_external_completion_freezes_roll_call_before_role_removal(db):
    live = NativeEvent(100, [42], status="active")
    guild = Guild([live])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    live.status = discord.EventStatus.completed
    await sync.event_changed(live)
    assert not member.role_ids and not await db.rows("SELECT 1 FROM interests")
    assert await sync.attendance.roster(1) == {42}
    assert not await db.rows("SELECT 1 FROM attendance")
    assert await db.one("SELECT 1 FROM jobs WHERE kind='roll_call'")


async def test_active_event_end_time_prompts_staff_even_without_discord_finish(db):
    live = NativeEvent(100, [42], status="active")
    guild = Guild([live])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    await db.write("UPDATE role_events SET ends=? WHERE id=100", (int(time.time()) - 1,))
    await sync.expire()
    await sync.expire()
    assert not member.role_ids
    assert await sync.attendance.roster(1) == {42}
    jobs = await db.rows("SELECT kind FROM jobs WHERE kind!='interest_dm'")
    assert jobs == [{"kind": "roll_call"}]
    assert (await db.one("SELECT closed_at FROM event_closures"))["closed_at"] is None


async def test_interest_click_while_blocked_creates_private_notice_without_role(db):
    upcoming = NativeEvent(100)
    guild = Guild([upcoming])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.attendance.reset(member.id, 1, 14, "Действующее ограничение")
    await sync.reconcile()
    await sync.delta(upcoming, member.id, True)
    await sync.delta(upcoming, member.id, True)
    assert not member.calls
    notices = await db.rows("SELECT data FROM jobs WHERE kind='interest_dm'")
    assert len(notices) == 1 and json.loads(notices[0]["data"])["blocked_until"]


async def test_restart_removes_stale_untracked_roles(db):
    guild = Guild([])
    member = guild.member(has_role=True)
    sync = sync_for(db, guild)
    assert await sync.reconcile()
    assert member.calls == ["remove"]


async def test_offline_unsubscribe_is_repaired(db):
    event = NativeEvent(100, [42])
    guild = Guild([event])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    event.user_ids.clear()
    restarted = sync_for(db, guild)
    assert await restarted.reconcile()
    assert not member.role_ids


async def test_partial_subscriber_read_never_replaces_snapshot(db):
    event = NativeEvent(100, [42])
    guild = Guild([event])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    event.fail = True
    assert not await sync.reconcile()
    assert member.role_ids == {2}
    assert await db.rows("SELECT * FROM interests") == [{"event_id": 100, "user_id": 42}]


async def test_failed_member_enumeration_preserves_snapshot(db):
    event = NativeEvent(100, [42])
    guild = Guild([event])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    event.user_ids.clear()
    guild.fail_members = True
    assert not await sync.reconcile()
    assert member.role_ids == {2}
    assert await db.rows("SELECT * FROM interests")


async def test_api_write_failure_is_retried(db):
    event = NativeEvent(100, [42])
    guild = Guild([event])
    member = guild.member()
    member.fail = True
    sync = sync_for(db, guild)
    assert not await sync.reconcile()
    assert sync.requested and sync.last_error
    member.fail = False
    assert await sync.reconcile()
    assert member.role_ids == {2}
    assert sync.last_error is None


async def test_snapshot_changed_during_reads_is_discarded(db):
    event = NativeEvent(100, [42])
    guild = Guild([event])
    member = guild.member()
    sync = sync_for(db, guild)
    event.on_users = sync.changed
    assert not await sync.reconcile()
    assert not member.calls
    assert not sync.initialized
    assert not await db.rows("SELECT * FROM interests")


async def test_all_subscribers_not_just_first_page(db):
    event = NativeEvent(100, range(1, 131))
    guild = Guild([event])
    for user_id in range(1, 131):
        guild.member(user_id)
    sync = sync_for(db, guild)
    assert await sync.reconcile()
    assert len(await db.rows("SELECT * FROM interests")) == 130
    assert all(member.role_ids == {2} for member in guild.members.values())


async def test_explicit_end_expires_and_open_end_waits_for_status(db):
    event = NativeEvent(100, [42])
    guild = Guild([event])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    await sync.expire()
    assert member.role_ids == {2}
    await db.write("UPDATE role_events SET ends=? WHERE id=100", (int(time.time()) - 1,))
    await sync.expire()
    assert not member.role_ids


async def test_expired_native_event_does_not_regrant(db):
    event = NativeEvent(100, [42], status="active", end=int(time.time()) - 1)
    event.start_time = datetime.fromtimestamp(int(time.time()) - 1000, UTC)
    guild = Guild([event])
    member = guild.member(has_role=True)
    sync = sync_for(db, guild)
    await sync.reconcile()
    await sync.delta(event, 42, True)
    assert not member.role_ids


async def test_hierarchy_failure_does_not_touch_data(db):
    guild = Guild([NativeEvent(100, [42])])
    member = guild.member()
    guild.me.top_role.position = 0
    sync = sync_for(db, guild)
    assert not await sync.reconcile()
    assert not member.calls
    assert "выше" in sync.last_error


async def test_stable_reconcile_does_not_fetch_every_subscriber_again(db):
    from unittest.mock import AsyncMock

    event = NativeEvent(100, [42])
    guild = Guild([event])
    member = guild.member(has_role=True)
    guild.fetch_member = AsyncMock(side_effect=AssertionError("No unnecessary member fetch"))
    sync = sync_for(db, guild)
    assert await sync.reconcile()
    assert member.role_ids == {2}
    guild.fetch_member.assert_not_awaited()


async def test_announce_preserves_tasks_and_prevents_duplicates(db):
    guild = Guild([])
    native = NativeEvent(500)
    guild.create_scheduled_event = AsyncMock(return_value=native)
    sync = sync_for(db, guild)
    future = int(time.time()) + 1000
    eid = await sync.bot.planner.create_event(
        "Party", future, future + 1000, "Ивент", 42, 42, description="Описание"
    )
    tid = await sync.bot.planner.add_task(eid, "Prep", 42, None, None, 42)
    assert await sync.announce(eid, "Discord voice", 42) == 500
    await sync.event_changed(native)
    assert len(await db.rows("SELECT * FROM events")) == 1
    assert (await sync.bot.planner.tasks(eid))[0]["id"] == tid
    with pytest.raises(UserError, match="уже связано"):
        await sync.announce(eid, "Discord voice", 42)
    guild.create_scheduled_event.assert_awaited_once()


async def test_publish_with_explicit_channel_copies_description_and_sends_cover_once(db):
    guild = Guild([])
    channel = Mock(spec=discord.VoiceChannel, id=77)
    guild.get_channel = {77: channel}.get
    start = int(time.time()) + 7_200
    native = NativeEvent(500, end=start + 5_400)
    native.start_time = datetime.fromtimestamp(start, UTC)
    native.name, native.description = "Турнир", "Раунд 1\nРаунд 2"
    guild.create_scheduled_event = AsyncMock(return_value=native)
    sync = sync_for(db, guild)
    planner = sync.bot.planner
    event = await planner.create_event(
        native.name,
        start,
        start + 5_400,
        "Ивент",
        42,
        42,
        description=native.description,
    )
    image = b"\x89PNG\r\n\x1a\n"
    with pytest.raises(UserError, match="выбери голосовой канал"):
        await sync.announce(event, None, 42)
    # A concurrent retry waits for the first announcement's local link.
    results = await asyncio.gather(
        sync.announce(event, None, 42, channel_id=77, image=image),
        sync.announce(event, None, 43, channel_id=77, image=image),
        return_exceptions=True,
    )
    assert results[0] == 500 and isinstance(results[1], UserError)
    guild.create_scheduled_event.assert_awaited_once()
    options = guild.create_scheduled_event.await_args.kwargs
    assert options["channel"] is channel and options["entity_type"] == discord.EntityType.voice
    assert "location" not in options
    assert options["description"] == native.description and options["image"] == image
    assert options["end_time"] == native.end_time
    assert (await planner.event(event))["ends"] == start + 5_400

    second = await planner.create_event(
        "Вторая игра", start, start + 10, "Ивент", 42, 42, description="Описание"
    )
    guild.create_scheduled_event.return_value = NativeEvent(501)
    await sync.announce(second, "Внешняя площадка", 42)
    options = guild.create_scheduled_event.await_args.kwargs
    assert options["entity_type"] == discord.EntityType.external and "channel" not in options
    assert options["location"] == "Внешняя площадка" and "image" not in options
    assert options["end_time"] == datetime.fromtimestamp(start + 10, UTC)


async def test_voice_can_publish_without_end_but_external_needs_one(db):
    guild = Guild([])
    channel = Mock(spec=discord.VoiceChannel, id=77)
    guild.get_channel = {77: channel}.get
    guild.create_scheduled_event = AsyncMock(return_value=NativeEvent(500))
    sync = sync_for(db, guild)
    start = int(time.time()) + 500
    event = await sync.bot.planner.create_event(
        "Party", start, start + 1, "Ивент", 42, 42, open_end=True, description="Описание"
    )
    with pytest.raises(UserError, match="должно быть окончание"):
        await sync.announce(event, "Внешнее место", 42)
    guild.create_scheduled_event.assert_not_awaited()
    await sync.announce(event, None, 42, channel_id=77)
    assert guild.create_scheduled_event.await_args.kwargs["end_time"] is None


async def test_reannounce_canceled_event_keeps_task_and_ignores_old_discord_updates(db):
    guild = Guild([])
    sync = sync_for(db, guild)
    planner = sync.bot.planner
    start = int(time.time()) + 7200
    old = NativeEvent(500, end=start + 3600)
    old.start_time = datetime.fromtimestamp(start, UTC)
    await sync.event_changed(old)
    event = (await planner.all_events())[0]["id"]
    task = await planner.add_task(event, "План", 42, None, None, 42)
    old.status = discord.EventStatus.canceled
    await sync.event_changed(old)
    await sync.edit_calendar_event(event, 42, starts=start + 60, title="Снова в эфире")
    await sync.event_changed(old, deleted=True)
    assert (await planner.event(event))["title"] == "Снова в эфире"

    new = NativeEvent(501, end=start + 3600)
    new.name = "Снова в эфире"
    new.start_time = datetime.fromtimestamp(start + 60, UTC)
    guild.create_scheduled_event = AsyncMock(
        side_effect=discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
        )
    )
    with pytest.raises(UserError, match="права"):
        await sync.announce(event, "Площадка", 42)
    assert (await planner.event(event))["discord_id"] == 500

    guild.create_scheduled_event.side_effect = None
    guild.create_scheduled_event.return_value = new
    assert await sync.announce(event, "Площадка", 42) == 501
    await sync.event_changed(old, deleted=True)
    rows = await planner.all_events()
    assert [(row["id"], row["discord_id"], row["state"]) for row in rows] == [
        (event, 501, "planning")
    ]
    assert (await planner.tasks(event))[0]["id"] == task


async def test_edit_linked_event_preserves_id_and_uses_current_discord_fields(db):
    guild = Guild([])
    sync = sync_for(db, guild)
    start = int(time.time()) + 10_000
    native = NativeEvent(500, end=start + 3_600)
    native.start_time = datetime.fromtimestamp(start, UTC)
    native.description = "Старое"
    await sync.event_changed(native)
    row = await db.one("SELECT id FROM events WHERE discord_id=500")
    event_id = row["id"]
    await sync.bot.planner.add_task(event_id, "План", 42, None, None, 42)
    guild.fetch_scheduled_event = AsyncMock(return_value=native)
    native.name = "Переименовано в Discord"

    async def edit(**kwargs):
        native.description = kwargs["description"]
        native.start_time = kwargs["start_time"]
        return native

    native.edit = AsyncMock(side_effect=edit)
    await sync.edit_calendar_event(event_id, 42, description="Свежее", starts=start + 60)
    guild.fetch_scheduled_event.assert_awaited_once_with(500, with_counts=False)
    sent = native.edit.await_args.kwargs
    assert sent["description"] == "Свежее"
    assert sent["start_time"] == datetime.fromtimestamp(start + 60, UTC)
    assert "end_time" not in sent and "name" not in sent
    event = await sync.bot.planner.event(event_id)
    assert event["discord_id"] == 500 and event["title"] == native.name
    assert event["description"] == "Свежее" and json.loads(event["group_names"]) == ["Ивент"]
    assert len(await sync.bot.planner.tasks(event_id)) == 1
    audit = await db.one("SELECT * FROM audit ORDER BY id DESC LIMIT 1")
    assert audit["actor_id"] == 42
    assert json.loads(audit["detail"])["description"] == {"was": "Старое", "now": "Свежее"}

    native.edit.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
    )
    with pytest.raises(UserError, match="права"):
        await sync.edit_calendar_event(event_id, 42, description="Отказ Discord")
    assert native.edit.await_args.kwargs["description"] == "Отказ Discord"
    assert (await sync.bot.planner.event(event_id))["description"] == "Свежее"
    with pytest.raises(UserError, match="нужен конец"):
        await sync.edit_calendar_event(event_id, 42, ends=None)


async def test_finish_one_event_keeps_other_subscription_role(db):
    first, second = NativeEvent(100, [42]), NativeEvent(101, [42])
    guild = Guild([first, second])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    first.status = discord.EventStatus.completed
    await sync.event_changed(first)
    assert member.role_ids == {2}


async def test_missing_native_event_offline_preserves_archive_and_history(db):
    guild = Guild([NativeEvent(100, [42])])
    member = guild.member()
    sync = sync_for(db, guild)
    await sync.reconcile()
    guild.events.clear()
    restarted = sync_for(db, guild)
    assert await restarted.reconcile()
    row = await db.one("SELECT * FROM events WHERE discord_id=100")
    assert row["state"] == "done"
    assert not member.role_ids
    assert await db.rows("SELECT * FROM audit WHERE action='discord.unavailable'")


async def test_cancel_published_event_stops_upcoming_notifications_and_preserves_card(db):
    guild = Guild([])
    sync = sync_for(db, guild)
    native = NativeEvent(500, end=int(time.time()) + 3600)
    await sync.event_changed(native)
    event = (await sync.bot.planner.all_events())[0]
    guild.fetch_scheduled_event = AsyncMock(return_value=native)
    native.edit = AsyncMock()
    await db.write("INSERT INTO interests(event_id,user_id) VALUES(500,42)")
    with pytest.raises(UserError, match="отменить"):
        await sync.bot.planner.archive_event(event["id"], 42, unpublished_only=True)
    await sync.cancel_event(event["id"], 42)
    native.edit.assert_awaited_once()
    assert native.edit.await_args.kwargs["status"] == discord.EventStatus.canceled
    row = await sync.bot.planner.event(event["id"])
    assert row["state"] == "canceled" and row["discord_id"] == 500
    assert (await db.one("SELECT status FROM role_events WHERE id=500"))["status"] == "canceled"
    assert not await db.rows("SELECT * FROM interests WHERE event_id=500")
    entry = await db.one("SELECT actor_id FROM audit WHERE action='event.cancel'")
    assert entry["actor_id"] == 42


async def test_auto_start_once_and_skip_stale_or_cancelled_events(db):
    now = int(time.time())
    live, late, cancelled = [NativeEvent(i) for i in (101, 102, 103)]
    guild = Guild([live, late, cancelled])
    sync = sync_for(db, guild)
    for event, start in ((live, now), (late, now - 2000), (cancelled, now - 1)):
        event.entity_type = discord.EntityType.voice
        event.start_time = datetime.fromtimestamp(start, UTC)
        event.edit = AsyncMock(wraps=event.edit)
        await sync.store_event_change(event)
    cancelled.status = discord.EventStatus.canceled
    await asyncio.gather(sync.start_due(now=now), sync.start_due(now=now))
    await sync_for(db, guild).start_due(now=now + 5)
    live.edit.assert_awaited_once()
    late.edit.assert_not_awaited()
    cancelled.edit.assert_not_awaited()
    ledger = await db.rows("SELECT native_id,outcome FROM native_starts ORDER BY native_id")
    assert [row["outcome"] for row in ledger] == ["started", "late", "canceled"]
