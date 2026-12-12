import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.db import Database
from eventops.domain import Planner, UserError
from eventops.event_sync import EventSyncButton, decide, deliver, diff_embed, latest


def native(**fields):
    return (
        dict(
            id=800,
            title="Турнир",
            description="Раунд",
            status="scheduled",
            starts=2000,
            ends=5600,
            open_end=False,
            native_channel_id=12,
            native_location=None,
            native_cover=None,
            created_by_julian=True,
        )
        | fields
    )


async def test_external_edits_merge_and_survive_restart_with_everything_linked(db, planner):
    eid = await planner.sync_native(native(), offer_notice=True)
    job = await planner.add_task(eid, "Открыть арену", 42, None, None, 42)
    await db.write("INSERT INTO role_events VALUES(800,'scheduled',5600)")
    await db.write("INSERT INTO interests(event_id,user_id,joined_at) VALUES(800,43,1234)")
    assert await planner.sync_native(native(title="Финал"), offer_notice=True) == eid
    original = await latest(db, eid)
    assert (
        await planner.sync_native(
            native(title="Финал", starts=6000, ends=9600, native_channel_id=15), offer_notice=True
        )
        == eid
    )
    assert (await db.one("SELECT status FROM event_sync_notices WHERE id=?", (original["id"],)))[
        "status"
    ] == "superseded"
    assert not await db.one("SELECT 1 FROM jobs WHERE kind='event_edited'")
    restarted = Database(db.path, guild_id=1)
    await restarted.open()
    try:
        row = await latest(restarted, eid)
        delta = json.loads(row["changes"])
        assert delta == {
            "title": {"was": "Турнир", "now": "Финал"},
            "starts": {"was": 2000, "now": 6000},
            "ends": {"was": 5600, "now": 9600},
            "native_channel_id": {"was": 12, "now": 15},
        }
        assert await Planner(restarted).task(job)
        assert (await restarted.one("SELECT joined_at FROM interests"))["joined_at"] == 1234
        assert (await Planner(restarted).event(eid))["native_channel_id"] == 15
        buttons = EventSyncButton(row["id"], "no")
        match = EventSyncButton.__discord_ui_compiled_template__.fullmatch(buttons.item.custom_id)
        restored = await EventSyncButton.from_custom_id(None, buttons.item, match)
        assert restored.notice == row["id"] and restored.answer == "no"
        guild = SimpleNamespace(id=1, owner_id=42)
        bot = SimpleNamespace(db=restarted, config=SimpleNamespace(organizer_role_id=0))
        owner = SimpleNamespace(id=42, roles=[])
        await decide(bot, row["id"], guild, owner, False)
        assert not await latest(restarted, eid)
        assert (await Planner(restarted).event(eid))["title"] == "Финал"
        assert not await restarted.one("SELECT 1 FROM jobs WHERE kind='discord_edit_post'")
    finally:
        await restarted.close()


async def test_event_sync_confirmation_pings_admitted_participants_once(db, planner):
    eid = await planner.sync_native(native(), offer_notice=True)
    await db.write("INSERT INTO role_events VALUES(800,'scheduled',5600)")
    await db.write("INSERT INTO interests(event_id,user_id) VALUES(800,43),(800,44)")
    await db.write("INSERT INTO announcement_defaults VALUES(1,10,NULL)")
    await db.write(
        "INSERT INTO reputation(user_id,score,strikes,venue_restricted) VALUES(44,30,0,1)"
    )
    await planner.sync_native(native(description="Два раунда"), offer_notice=True)
    row = await latest(db, eid)
    assert "Два раунда" in diff_embed(row).fields[0].value
    ch = Mock(spec=discord.TextChannel, id=10, type=discord.ChannelType.text)
    ch.permissions_for.return_value = discord.Permissions.all()
    ch.send = AsyncMock()
    guild = SimpleNamespace(id=1, owner_id=42, me=object(), get_channel={10: ch}.get)
    bot = SimpleNamespace(db=db, config=SimpleNamespace(organizer_role_id=0))
    with pytest.raises(UserError, match="организатора"):
        await decide(bot, row["id"], guild, SimpleNamespace(id=43, roles=[]), True)
    owner = SimpleNamespace(id=42, roles=[])
    claims = await asyncio.gather(
        decide(bot, row["id"], guild, owner, True),
        decide(bot, row["id"], guild, owner, True),
        return_exceptions=True,
    )
    assert sum(isinstance(c, UserError) for c in claims) == 1
    posts = await db.rows("SELECT * FROM jobs WHERE kind='discord_edit_post'")
    assert len(posts) == 1
    job = posts[0]
    assert await deliver(bot, guild, job, json.loads(job["data"])) == "sent"
    ch.send.assert_awaited_once()
    assert ch.send.await_args.args == ("<@43>",)
    assert not ch.send.await_args.kwargs["allowed_mentions"].everyone
