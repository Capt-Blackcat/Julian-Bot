import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.db import Database
from eventops.domain import Planner, UserError
from eventops.journal import flush
from eventops.migrations import MIGRATIONS, SCHEMA_VERSION
from eventops.moderation import can_manage, change, expire
from eventops.moderation_ui import CaseForm, CasePanel


async def test_moderation_role_rechecked_on_form_and_expiry(db):
    guild = SimpleNamespace(id=1, owner_id=99)
    bot = SimpleNamespace(db=db, config=SimpleNamespace(guild_id=1, organizer_role_id=3))
    member = Mock(spec=discord.Member, id=42, roles=[discord.Object(id=3)], bot=False)
    i = SimpleNamespace(user=member, guild=guild, guild_id=1, id=123, response=AsyncMock())
    assert await can_manage(bot, i)
    await db.write("UPDATE instance SET moderation_roles='[7]'")
    assert not await can_manage(bot, i)
    panel = CasePanel(bot, 42, 99)
    member.roles = [discord.Object(id=7)]
    assert await panel.interaction_check(i)
    form = CaseForm(panel, "watch", None)
    member.roles = []
    with pytest.raises(UserError):
        await form.on_submit(i)
    key = await change(db, 99, 42, 100, "create", "Причина", kind="watch", days=1, now=1)
    await expire(db, 86401)
    assert (await db.one("SELECT closed FROM moderation_cases WHERE id=?", (key,)))[
        "closed"
    ] == 86401
    assert not await db.one("SELECT 1 FROM jobs WHERE kind LIKE 'moderation_%'")
    assert not await db.one("SELECT 1 FROM reputation WHERE user_id=99")


async def test_private_journal_rechecks_destination_and_consumes_once(db, planner):
    await db.write("DELETE FROM journal_outbox")
    guild = SimpleNamespace(id=1, default_role=object(), me=object(), unavailable=False)
    ch = Mock(spec=discord.TextChannel, id=123)
    ch.send = AsyncMock()
    guild.get_channel = lambda cid: ch if cid == 123 else None
    bot = SimpleNamespace(db=db, config=SimpleNamespace(guild_id=1), get_guild=lambda _: guild)
    await planner.add_group("Команда", "ADM", actor=42)
    ch.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
    await flush(bot)
    ch.send.assert_not_awaited()
    await db.write("UPDATE journal_outbox SET retry_at=0")
    ch.permissions_for.side_effect = lambda who: discord.Permissions(
        view_channel=who is guild.me, send_messages=True
    )
    await asyncio.gather(flush(bot), flush(bot))
    ch.send.assert_awaited_once()
    assert not await db.one("SELECT 1 FROM journal_outbox")
    assert not await db.one("SELECT 1 FROM changes WHERE operation='group.create'")


async def test_upgrade_from_beta_preserves_notes_native_state_and_settings(tmp_path, monkeypatch):
    db = Database(tmp_path / "beta.db")
    with monkeypatch.context() as patch:
        for v in list(MIGRATIONS):
            if v >= 40300:
                patch.delitem(MIGRATIONS, v)
        await db.open()
        try:
            planner = Planner(db)
            group = await planner.add_group("Игры", "MEM", actor=42, native_import=True)
            # Seed the old schema before running today's migrations.
            eid = 1
            await db.write(
                "INSERT INTO events(id,title,starts,ends,state,discord_id) "
                "VALUES(1,'Игра',100,200,'planning',800)"
            )
            await db.write(
                "INSERT INTO event_groups(event_id,group_id) VALUES(?,?)", (eid, group["id"])
            )
            await db.write("UPDATE entity_sequences SET last_id=1 WHERE kind='event'")
            await planner.note(eid, 42, "Старая заметка")
            await db.write("INSERT INTO interests(event_id,user_id) VALUES(800,43)")
        finally:
            await db.close()
    await db.open()
    try:
        assert (await db.one("PRAGMA user_version"))["user_version"] == SCHEMA_VERSION
        assert await db.one("SELECT id FROM events WHERE discord_id=800 AND native_pristine=0")
        assert await db.one("SELECT id FROM audit WHERE action='note'")
        assert not await db.one("SELECT id FROM audit WHERE action!='note'")
        assert await db.one(
            "SELECT user_id FROM interests WHERE event_id=800 AND joined_at IS NULL"
        )
        assert not await db.one("SELECT id FROM journal_outbox")
        assert not await db.rows("PRAGMA foreign_key_check")
    finally:
        await db.close()
