import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.cloning import ClonePlan, apply_clone, preview_clone
from eventops.deliveries import enqueue_delivery
from eventops.domain import UserError
from eventops.task_dm import MemberTask
from eventops.task_reminders import save_schedule


async def test_repeated_clone_copies_the_tree_once(db, planner, eid):
    primary = await planner.add_task(eid, "Первая", 42, None, None, 42)
    root = await planner.add_task(eid, "Вторая", None, None, None, 42)
    await planner.add_task(eid, "Подзадача", 43, root, primary, 42)
    groups = tuple(await planner.event_group_ids(eid))
    plan = ClonePlan("event", eid, "Копия", groups=groups, children=True, dependencies=True)
    data = await preview_clone(db, plan)

    async def run():
        return await apply_clone(db, plan, 42, "clone:test", data["fingerprint"])

    first, second = await asyncio.gather(run(), run())
    assert first == second and first != eid
    copy = await planner.event(first)
    assert copy["state"] == "draft" and copy["discord_id"] is None and copy["starts"] is None
    a, b, c = await planner.tasks(first)
    assert (c["parent_id"], c["depends_on"]) == (b["id"], a["id"])
    assert all(t["state"] == "todo" and not t["owner_id"] for t in (a, b, c))


async def test_stale_assignment_and_cross_group_reminder_are_rejected(db, planner, eid):
    task = await planner.add_task(eid, "Работа", 43, None, None, 42)
    revision = (await planner.task(task))["revision"]
    await planner.change_task(task, 42, owner=44)
    with pytest.raises(UserError, match="изменилась"):
        await planner.change_task(task, 43, state="doing", assigned_only=True, expected=revision)
    with pytest.raises(UserError, match="недоступно"):
        await planner.change_task(task, 43, state="doing", assigned_only=True)
    with pytest.raises(UserError, match="группу этого события"):
        await save_schedule(
            db, 42, "group", task_id=task, group_id=(await planner.group("Ивент"))["id"]
        )
    assert (await planner.task(task))["reminder_mode"] == "off"


async def test_delivery_quota_and_duplicate_confirmation_are_atomic(db):
    targets = [("dm", i, {"source": "event", "id": 9}) for i in range(1, 51)]
    await asyncio.gather(*(enqueue_delivery(db, "first", 42, targets) for _ in range(3)))
    second = await asyncio.gather(
        enqueue_delivery(db, "second", 42, targets),
        enqueue_delivery(db, "third", 42, targets),
        return_exceptions=True,
    )
    assert sum(isinstance(x, UserError) for x in second) == 1
    assert (await db.one("SELECT count(*) AS n FROM deliveries"))["n"] == 100


async def test_dm_panel_rechecks_membership_and_hides_adm_context(db, planner):
    group = await planner.add_group("Скрытая группа", "ADM", actor=42)
    event = await planner.create_event(
        "Закрытая подготовка", None, None, None, 42, 42, description="Закрыто", group_id=group["id"]
    )
    tid = await planner.add_task(event, "Моя задача", 43, None, None, 42)
    member = SimpleNamespace(
        id=43, bot=False, guild_permissions=discord.Permissions.none(), roles=[]
    )
    guild = SimpleNamespace(id=1, owner_id=42, fetch_member=AsyncMock(return_value=member))
    bot = SimpleNamespace(
        db=db,
        planner=planner,
        config=SimpleNamespace(guild_id=1, organizer_role_id=5),
        get_guild=lambda _: guild,
    )
    view = MemberTask(bot, 1, 43, tid)
    interaction = SimpleNamespace(
        user=member,
        guild_id=None,
        response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    assert "Закрытая подготовка" not in (await view.render()).description
    assert {item.label for item in view.children}.isdisjoint(
        {"В архив", "Клонировать", "Поля задачи"}
    )
    await view.start.callback(interaction)
    assert (await planner.task(tid))["state"] == "doing"
    with pytest.raises(UserError, match="недоступно"):
        await view.archive.callback(interaction)
    await planner.change_task(tid, 42, owner=44)
    with pytest.raises(UserError, match="недоступна"):
        await view.done.callback(interaction)


async def test_queue_history_expires_without_deleting_receipts(db):
    from eventops.queue_ui import FILTERS, queue_rows
    from eventops.recovery import prune_audit

    await db.write(
        "INSERT INTO jobs(key,kind,subject_id,data,status) VALUES"
        "('old','interest_dm',1,'{}','skipped'),"
        "('new','interest_dm',2,'{}','skipped'),"
        "('active','review_setup',3,'{}','queued')"
    )
    old = await db.one("SELECT id FROM jobs WHERE key='old'")
    new = await db.one("SELECT id FROM jobs WHERE key='new'")
    active = await db.one("SELECT id FROM jobs WHERE key='active'")
    await db.write(
        "UPDATE queue_history SET changed_at=unixepoch()-86401 "
        "WHERE source='jobs' AND entry_key=json_array(?)",
        (old["id"],),
    )
    rows = await queue_rows(db, FILTERS["problems"][1], 0)
    assert {r["id"] for r in rows if r["source_key"] == "jobs"} == {new["id"]}
    rows = await queue_rows(db, FILTERS["open"][1], 0)
    assert active["id"] in {r["id"] for r in rows if r["source_key"] == "jobs"}
    await prune_audit(db)
    assert await db.one("SELECT id FROM jobs WHERE key='old'")
    assert not await db.one(
        "SELECT 1 FROM queue_history WHERE source='jobs' AND entry_key=json_array(?)",
        (old["id"],),
    )
    await db.write("UPDATE jobs SET status='queued' WHERE key='old'")
    await db.write("UPDATE jobs SET status='sent' WHERE key='old'")
    rows = await queue_rows(db, FILTERS["sent"][1], 0)
    assert old["id"] in {r["id"] for r in rows if r["source_key"] == "jobs"}


async def test_queue_history_reminder_keys_are_independent(db):
    from eventops.queue_ui import FILTERS, queue_rows

    await db.write(
        "INSERT INTO reminder_deliveries(kind,subject_id,due,minutes,status) VALUES"
        "('discord:dm:1',123,2000000000,15,'uncertain'),"
        "('discord:dm:2',123,2000000000,15,'uncertain')"
    )
    await db.write(
        "UPDATE queue_history SET changed_at=unixepoch()-86401 WHERE source='reminder_deliveries'"
        " AND entry_key=json_array('discord:dm:1',123,2000000000,15)"
    )
    rows = await queue_rows(db, FILTERS["problems"][1], 0)
    assert len([r for r in rows if r["source_key"] == "reminder_deliveries"]) == 1


async def test_failure_channel_final_only_private_and_deduplicated(db):
    from eventops.failures import flush_failures

    channel = Mock(spec=discord.TextChannel, id=22)
    channel.send = AsyncMock()
    guild = SimpleNamespace(
        id=1,
        owner_id=50,
        me=object(),
        default_role=object(),
        get_channel=lambda _: channel,
        get_role=lambda rid: discord.Object(id=rid),
        unavailable=False,
    )
    bot = SimpleNamespace(get_guild=lambda _: guild, config=SimpleNamespace(guild_id=1), db=db)
    channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True, embed_links=True
    )
    await db.write("UPDATE instance SET failure_channel=22,setup_role_id=30,curator_user_id=40")
    await db.write("""INSERT INTO deliveries(operation,actor_id,kind,target,data)
        VALUES('ticket',99,'dm',123,'{"source":"post","text":"Hello @everyone"}')""")
    for state in ("sending", "queued", "skipped", "sent"):
        await db.write("UPDATE deliveries SET status=?", (state,))
        assert not await db.one("SELECT 1 FROM failure_alerts")
    await db.write("UPDATE deliveries SET status='denied'")
    await flush_failures(bot)
    channel.send.assert_not_awaited()
    channel.permissions_for.side_effect = lambda who: discord.Permissions(
        view_channel=who != guild.default_role, send_messages=True, embed_links=True
    )
    await db.write("UPDATE failure_alerts SET retry_at=0")
    await asyncio.gather(flush_failures(bot), flush_failures(bot))
    channel.send.assert_awaited_once()
    content = channel.send.await_args.args[0]
    assert "<@&30>" in content and "<@40>" in content and "<@123>" in content
    options = channel.send.await_args.kwargs
    assert "Hello" in options["embed"].description
    assert not options["allowed_mentions"].everyone
    assert [u.id for u in options["allowed_mentions"].users] == [40]
    assert not await db.one("SELECT 1 FROM failure_alerts")
    assert await db.one("SELECT 1 FROM queue_history WHERE source='deliveries'")


async def test_failures_follow_receipt_reactivation_and_expiry(db):
    from eventops.failures import describe
    from eventops.recovery import prune_audit

    await db.write("UPDATE instance SET failure_channel=22")
    await db.write("""INSERT INTO jobs(key,kind,subject_id,data,user_id,status) VALUES
        ('a','moderation_dm',1,'{"reason":"secret"}',42,'closed_dm')""")
    row = await db.one("SELECT * FROM failure_alerts")
    title, target, body = await describe(db, row)
    assert "42" in target and "secret" not in body
    await db.write("UPDATE jobs SET status='queued'")
    assert not await db.one("SELECT 1 FROM failure_alerts")
    await db.write("""INSERT INTO reminder_deliveries(kind,subject_id,due,minutes,status) VALUES
        ('discord:dm:42',77,23456,5,'uncertain'),('discord:dm:43',77,23456,5,'failed')""")
    assert len(await db.rows("SELECT 1 FROM failure_alerts")) == 2
    await db.write("UPDATE queue_history SET changed_at=unixepoch()-86410")
    await prune_audit(db)
    assert not await db.one("SELECT 1 FROM failure_alerts")
    assert len(await db.rows("SELECT 1 FROM reminder_deliveries")) == 2
