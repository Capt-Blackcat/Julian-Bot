import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.deliveries import delivery_body
from eventops.domain import UserError
from eventops.meetings import invite, refresh_invitations, respond
from eventops.notifications import Notifier
from eventops.task_dm import MemberTask
from eventops.ui import TaskSettings, TaskView


@pytest.mark.parametrize("side", ["ADM", "MEM"])
async def test_meeting_invitations_proposals_and_reminders(db, planner, side):
    now = int(time.time())
    start = now + 7200
    everyone = SimpleNamespace(id=1)
    team = SimpleNamespace(id=51)
    lead = SimpleNamespace(id=42, roles=[], bot=False)
    direct = SimpleNamespace(id=43, roles=[team], bot=False)
    by_role = SimpleNamespace(id=44, roles=[team], bot=False)
    team.members = [direct, by_role]
    people = {u.id: u for u in (lead, direct, by_role)}
    chan = Mock(spec=discord.TextChannel, id=110, type=discord.ChannelType.text)
    chan.permissions_for = lambda member: discord.Permissions(
        view_channel=side == "MEM" or member != everyone, send_messages=True
    )
    guild = SimpleNamespace(
        id=1,
        owner_id=42,
        unavailable=False,
        default_role=everyone,
        me=object(),
        get_member=people.get,
        fetch_member=AsyncMock(side_effect=people.get),
        get_channel={110: chan}.get,
        get_role={51: team}.get,
    )
    bot = SimpleNamespace(
        db=db,
        planner=planner,
        get_guild=lambda _: guild,
        config=SimpleNamespace(guild_id=1, organizer_role_id=None, event_role_id=None),
    )
    await planner.add_group("Команда", side, actor=42)
    eid = await planner.create_event(
        "Планирование",
        start,
        start + 3600,
        "Команда",
        43,
        42,
        description="Обсудить сроки",
        mem_meeting=side == "MEM",
    )
    from zoneinfo import ZoneInfo

    from eventops.ui import EventsView, matching_events

    bot.config.timezone = ZoneInfo("UTC")
    catalog = EventsView(bot, 42, "", kind="meet")
    await catalog.render()
    assert {"Создать мит · ADM", "Создать мит · MEM"} <= {
        getattr(c, "label", None) for c in catalog.children
    }
    assert [r["id"] for r in await matching_events(bot, "", kind="meet")] == [eid]
    assert not await matching_events(bot, "", kind="event")
    await planner.edit_event(eid, 42, roles=[51])
    rev = (await planner.event(eid))["meeting_revision"]
    with pytest.raises(UserError):
        await invite(bot, guild, direct, eid, rev, 110, {43, 44})
    await invite(bot, guild, lead, eid, rev, 110, {43, 44})
    with pytest.raises(UserError):
        await invite(bot, guild, lead, eid, rev, 110, {43, 44})
    queued = await db.rows("SELECT * FROM deliveries ORDER BY id")
    assert len(queued) == 3
    target, body, options = await delivery_body(bot, guild, queued[0])
    assert target is direct and len(options["view"].children) == 2
    assert side in options["embed"].title
    assert "Планирование" in body
    assert options["embed"].description == "Обсудить сроки"
    late = SimpleNamespace(id=45, roles=[team], bot=False)
    team.members.append(late)
    people[45] = late
    with pytest.raises(UserError):
        await respond(db, guild, eid, rev, late, "yes")
    await invite(bot, guild, lead, eid, rev, 110, {45})
    assert (await db.one("SELECT count(*) AS n FROM deliveries WHERE target=43"))["n"] == 1
    team.members.remove(late)
    late.roles = []
    by_role.roles = []
    with pytest.raises(UserError):
        await respond(db, guild, eid, rev, by_role, "yes")
    by_role.roles = [team]
    await respond(db, guild, eid, rev, direct, "yes")
    await respond(db, guild, eid, rev, direct, "yes")
    await respond(db, guild, eid, rev, by_role, "suggest", starts=start + 60)
    p = (await db.one("SELECT id FROM meeting_proposals"))["id"]
    proposal_job = await db.one("SELECT * FROM deliveries WHERE target=42")
    assert len((await delivery_body(bot, guild, proposal_job))[2]["view"].children) == 3
    with pytest.raises(UserError):
        await respond(db, guild, eid, rev, direct, "accept", p)
    await respond(db, guild, eid, rev, lead, "keep", p)
    assert (await planner.event(eid))["starts"] == start
    await respond(db, guild, eid, rev, by_role, "suggest", starts=start + 120)
    p = (await db.one("SELECT max(id) AS id FROM meeting_proposals"))["id"]
    await respond(db, guild, eid, rev, lead, "accept", p)
    event = await planner.event(eid)
    assert (event["starts"], event["ends"]) == (start + 120, start + 3720)
    with pytest.raises(UserError):
        await respond(db, guild, eid, rev, direct, "yes")
    await refresh_invitations(db, guild)
    await refresh_invitations(db, guild)
    assert (await db.one("SELECT count(*) AS n FROM deliveries WHERE operation LIKE '%:update:%'"))[
        "n"
    ] == 3
    embed = await TaskView(bot, 42, eid).render()
    assert any(f.name == "Подтвердили · 0" for f in embed.fields)
    assert any(f.name == "Без ответа · 2" for f in embed.fields)
    await Notifier(bot).process(now=event["starts"] - 900, native_ready=False)
    await Notifier(bot).process(now=event["starts"] - 895, native_ready=False)
    reminders = await db.rows("SELECT * FROM deliveries WHERE operation LIKE '%:reminder:%'")
    assert len(reminders) == 3
    await db.write("INSERT INTO muted_planner_reminders VALUES(?,?)", (eid, 43))
    assert await delivery_body(bot, guild, next(r for r in reminders if r["target"] == 43)) is None


async def test_project_links_and_role_only_access(db, planner, eid):
    group = await planner.add_group("Разработка", "ADM", actor=42)

    async def project(name):
        return await planner.create_event(
            name, None, None, None, 42, 42, group_id=group["id"], description=name, project=True
        )

    left, right = await project("Клиент"), await project("Сервис")
    parent = await planner.add_task(left, "Карточка", None, None, None, 42)
    child = await planner.add_task(left, "Экран", None, parent, None, 42, roles=[51])
    other = await planner.add_task(right, "Данные", 43, None, None, 42)
    public = await planner.add_task(eid, "Запуск", None, None, None, 42)
    await planner.change_task(child, 42, dependency=other, related=[other])
    with pytest.raises(UserError):
        await planner.change_task(other, 42, dependency=parent)
    with pytest.raises(UserError):
        await planner.change_task(child, 42, related=[public])
    with pytest.raises(UserError):
        await planner.change_task(child, 42, state="doing")
    with pytest.raises(UserError):
        await planner.archive_event(right, 42)
    assert [r["id"] for r in await planner.assigned_tasks(44, roles=[51])] == [child]
    member = SimpleNamespace(id=44, bot=False, roles=[SimpleNamespace(id=51)])
    guild = SimpleNamespace(id=1, owner_id=42, fetch_member=AsyncMock(return_value=member))
    bot = SimpleNamespace(
        db=db,
        planner=planner,
        get_guild=lambda _: guild,
        config=SimpleNamespace(guild_id=1, organizer_role_id=None),
    )
    view = MemberTask(bot, 1, 44, child)
    task, admin = await view.current_access()
    assert not admin
    await planner.change_task(other, 42, state="completed")
    await planner.change_task(
        child, 44, state="doing", assigned_only=True, actor_roles=task["viewer_roles"]
    )
    member.roles = []
    with pytest.raises(UserError):
        await view.current_access()
    card = TaskSettings(bot, 42, child)
    embed = await card.render()
    assert embed.title == f"ADM-{group['id']}РАЗ-{child} · Экран"
    assert {r["id"] for r in await planner.task_neighbors(task)} == {parent, other}
    assert any("Связанные задачи" in (getattr(b, "label", None) or "") for b in card.children)


async def test_upgrade_preserves_adm_meeting_tasks(tmp_path, monkeypatch):
    from eventops.db import Database
    from eventops.domain import Planner
    from eventops.migrations import MIGRATIONS

    db = Database(tmp_path / "upgrade.db")
    with monkeypatch.context() as patch:
        for version in list(MIGRATIONS):
            if version >= 40205:
                patch.delitem(MIGRATIONS, version)
        await db.open()
        planner = Planner(db)
        await planner.add_group("Команда", "ADM", actor=42)
        meeting = await db.write(
            "INSERT INTO events(title,description,open_end,creator_id) VALUES('Ретро','Итоги',1,42)"
        )
        await db.write("INSERT INTO event_groups SELECT ?,id FROM groups", (meeting,))
        await db.write("INSERT INTO tasks(event_id,title) VALUES(?,?)", (meeting, "Итоги"))
        await db.close()
    await db.open()
    try:
        event = await planner.event(meeting)
        assert event["project"] and event["creator_id"] == 42
        assert [r["title"] for r in await planner.tasks(meeting)] == ["Итоги"]
        assert not await db.rows("SELECT * FROM deliveries")
        assert not await db.rows("PRAGMA foreign_key_check")
    finally:
        await db.close()
