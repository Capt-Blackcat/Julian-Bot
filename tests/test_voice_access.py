from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from eventops.attendance import Attendance
from eventops.voice_access import sync_voice_access


async def test_good_reputation_releases_voice_latch(db):
    attendance = Attendance(db)
    state = await attendance.adjust_balance(42, 1, -20, "Спорная", 10)
    assert state.access == "warn" and not state.venue_restricted
    state = await attendance.adjust_balance(42, 1, -15, "Подорванная", 11)
    assert state.access == "approval" and state.venue_restricted
    state = await attendance.adjust_balance(42, 1, 15, "Частичное восстановление", 12)
    assert state.access == "approval" and state.venue_restricted
    state = await attendance.adjust_balance(42, 1, 10, "Хорошая", 13)
    assert state.access == "open" and not state.venue_restricted


async def test_voice_overrides_are_scoped_and_restore_prior_fields(db, planner):
    role = Mock(spec=discord.Role, id=8)
    other = Mock(spec=discord.Role, id=9)
    member = Mock(spec=discord.Member, id=42, bot=False, roles=[role, other])
    member.guild_permissions = discord.Permissions.none()
    channel = Mock(spec=discord.VoiceChannel, id=10)
    overrides = {
        9: discord.PermissionOverwrite(view_channel=True),
        8: discord.PermissionOverwrite(speak=False),
    }
    channel.overwrites_for.side_effect = lambda target: discord.PermissionOverwrite(
        **dict(overrides.get(target.id, discord.PermissionOverwrite()))
    )
    channel.permissions_for.return_value = discord.Permissions(manage_roles=True)

    async def patch(target, *, overwrite, reason):
        overrides[target.id] = overwrite or discord.PermissionOverwrite()

    channel.set_permissions = AsyncMock(side_effect=patch)
    guild = SimpleNamespace(
        id=1,
        owner_id=99,
        me=object(),
        get_channel={10: channel}.get,
        get_member={42: member}.get,
        get_role={8: role}.get,
    )
    service = SimpleNamespace(
        db=db, bot=SimpleNamespace(config=SimpleNamespace(voice_channel_id=10))
    )
    first = await planner.create_event("Первое", None, None, "Ивент", 1, 1, description="Войс")
    second = await planner.create_event("Второе", None, None, "Ивент", 1, 1, description="Войс")
    await db.write(
        "UPDATE events SET discord_id=id+100,native_channel_id=10 WHERE id IN (?,?)",
        (first, second),
    )
    await db.write("INSERT INTO event_admissions VALUES(?,?,?,1)", (first, 42, 1))
    candidates = [dict(user_id=42, blocked_until=None, venue_restricted=True)]
    await sync_voice_access(service, guild, role, candidates, 1)
    assert overrides[8].view_channel is False and overrides[8].connect is False
    assert overrides[42].view_channel is False
    await db.write("UPDATE events SET state='canceled' WHERE id=?", (second,))
    await sync_voice_access(service, guild, role, candidates, 2)
    assert overrides[42].view_channel is True
    candidates[0]["blocked_until"] = 10
    await sync_voice_access(service, guild, role, candidates, 3)
    assert overrides[42].view_channel is False
    overrides[42].speak = False
    await sync_voice_access(service, guild, role, [], 11)
    assert overrides[42].view_channel is None and overrides[42].speak is False
    await sync_voice_access(service, guild, None, [], 11)
    assert overrides[8].view_channel is None and overrides[8].speak is False
