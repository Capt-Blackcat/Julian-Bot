import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import discord
import pytest

from eventops.bot import EventBot
from eventops.config import Config
from eventops.domain import UserError
from eventops.role_admin import safe_role
from eventops.role_guard import appoint, execute, refresh_protection, state


class Role:
    def __init__(self, rid, managed=False, **flags):
        self.id, self.managed = rid, managed
        self.permissions = discord.Permissions(**flags)
        self.fail = False

    def __lt__(self, other):
        return self.id < other.id

    def __ge__(self, other):
        return self.id >= other.id

    def is_default(self):
        return self.id == 7

    async def edit(self, permissions, reason):
        if self.fail:
            raise OSError
        self.permissions = permissions
        return self


@pytest.fixture
async def server(tmp_path):
    bot = EventBot(Config("fake", 7, 8, 30, ZoneInfo("UTC"), tmp_path / "guard.db"))
    await bot.db.open()
    roles = {
        r.id: r
        for r in (
            Role(7, send_messages=True, manage_messages=True),
            Role(8),
            Role(9),
            Role(10, administrator=True, ban_members=True, manage_roles=True, view_channel=True),
            Role(11, managed=True, kick_members=True),
            Role(30, moderate_members=True),
            Role(40, managed=True, administrator=True),
            Role(41, administrator=True),
        )
    }
    me = NS(
        id=55,
        roles=[roles[7], roles[40]],
        top_role=roles[40],
        guild_permissions=discord.Permissions.all(),
    )
    user = NS(id=66, roles=[roles[30]], bot=False, guild_permissions=discord.Permissions.all())
    channel = NS(
        id=50,
        category_id=None,
        overwrites={
            roles[10]: discord.PermissionOverwrite(manage_channels=True, send_messages=False),
            discord.Object(id=66): discord.PermissionOverwrite(manage_messages=True),
        },
    )

    async def update(role, overwrite, reason):
        channel.overwrites[role] = overwrite

    channel.set_permissions = AsyncMock(side_effect=update)
    guild = NS(
        id=7,
        owner_id=90,
        me=me,
        get_role=roles.get,
        fetch_roles=AsyncMock(return_value=list(roles.values())),
        fetch_channels=AsyncMock(return_value=[channel]),
        fetch_member=AsyncMock(side_effect=lambda uid: me if uid == 55 else user),
    )
    interaction = NS(
        guild=guild,
        guild_id=7,
        user=user,
        client=bot,
        response=NS(send_message=AsyncMock(), defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    try:
        yield bot, interaction, roles, channel
    finally:
        await bot.db.close()


async def delegate(bot, i, roles):
    await appoint(bot, i.guild, 90, 9)
    i.user.roles = [roles[9]]


async def test_owner_delegation_and_recheck(server):
    bot, i, roles, _ = server
    service = bot.tree.get_command("с").get_command("сервис")
    lock = service.get_command("заблокировать")
    for cmd in [lock, service.get_command("командор"), service.get_command("восстановить")]:
        with pytest.raises(discord.app_commands.CheckFailure):
            await cmd._check_can_run(i)
    for rid in [7, 8, 11]:
        with pytest.raises(UserError):
            await appoint(bot, i.guild, 90, rid)
    with pytest.raises(UserError):
        await appoint(bot, i.guild, 66, 9)
    await delegate(bot, i, roles)
    with pytest.raises(UserError):
        safe_role(bot, i.guild, 9)
    assert await lock._check_can_run(i)
    with pytest.raises(discord.app_commands.CheckFailure):
        await service.get_command("командор")._check_can_run(i)
    await lock.callback(i)
    view = i.response.send_message.await_args.kwargs["view"]
    i.user.roles = []
    with pytest.raises(UserError):
        await view.children[0].callback(i)
    assert (await state(bot))["guard_state"] == "idle"
    i.user.roles = [roles[9]]
    i.guild_id = 999
    with pytest.raises(UserError):
        await execute(bot, i, False, 1)


async def test_lock_channels_restart_restore(server):
    bot, i, roles, c = server
    await delegate(bot, i, roles)
    before = {rid: r.permissions.value for rid, r in roles.items()}
    results = await asyncio.gather(
        execute(bot, i, False, 1), execute(bot, i, False, 1), return_exceptions=True
    )
    assert sum(isinstance(x, UserError) for x in results) == 1
    assert roles[10].permissions == discord.Permissions(view_channel=True)
    assert roles[7].permissions == discord.Permissions(send_messages=True)
    assert not roles[30].permissions.moderate_members
    assert roles[41].permissions.administrator and roles[11].permissions.kick_members
    assert c.overwrites[roles[10]].manage_channels is None
    assert c.overwrites[roles[10]].send_messages is False
    assert c.overwrites[discord.Object(id=66)].manage_messages
    await bot.db.close()
    await bot.db.open()
    await refresh_protection(bot)
    with pytest.raises(UserError):
        safe_role(bot, i.guild, 10)
    await execute(bot, i, False, 2)
    assert c.set_permissions.await_count == 1
    roles[10].permissions.add_reactions = True
    await execute(bot, i, True, 3)
    assert c.overwrites[roles[10]].manage_channels
    assert roles[10].permissions.add_reactions
    roles[10].permissions.add_reactions = False
    assert {rid: r.permissions.value for rid, r in roles.items()} == before
    assert bot.protected_role_ids == {9}
    assert not await bot.db.rows("SELECT * FROM role_guard")
    with pytest.raises(UserError):
        await execute(bot, i, True, 4)


async def test_partial_and_interrupted_changes(server):
    bot, i, roles, c = server
    await delegate(bot, i, roles)
    roles[10].fail = True
    assert "Не завершено" in await execute(bot, i, False, 1)
    roles[10].fail = False
    await execute(bot, i, False, 2)
    assert not roles[10].permissions.administrator
    roles[10].fail = True
    assert "Не завершено" in await execute(bot, i, True, 3)
    assert (await state(bot))["guard_state"] == "restoring"
    with pytest.raises(UserError):
        await execute(bot, i, False, 4)
    roles[10].fail = False
    await execute(bot, i, True, 4)
    assert roles[10].permissions.administrator

    async def lost_response(permissions, reason):
        roles[10].permissions = permissions
        raise asyncio.CancelledError

    original = roles[10].edit
    roles[10].edit = lost_response
    with pytest.raises(asyncio.CancelledError):
        await execute(bot, i, False, 5)
    assert await bot.db.one("SELECT 1 FROM role_guard WHERE step='attempted'")
    assert not roles[10].permissions.administrator
    roles[10].edit = original
    assert await bot.db.one("SELECT 1 FROM role_guard WHERE role_id=30 AND step='planned'")
    roles[30].permissions.moderate_members = False
    await execute(bot, i, True, 6)
    assert roles[10].permissions.administrator
    assert not roles[30].permissions.moderate_members


async def test_guard_cannot_strip_own_recovery_access(server):
    bot, i, roles, _ = server
    await delegate(bot, i, roles)
    roles[40].permissions = discord.Permissions.none()
    i.guild.me.roles.append(roles[10])
    with pytest.raises(UserError):
        await execute(bot, i, False, 1)
    assert roles[10].permissions.administrator
    assert not await bot.db.rows("SELECT * FROM role_guard")


async def test_guard_preserves_later_denials_and_skips_unrestorable_roles(server):
    bot, i, roles, c = server
    await delegate(bot, i, roles)
    roles[40].permissions = discord.Permissions(manage_roles=True, manage_channels=True)
    result = await execute(bot, i, False, 1)
    assert "<@&10>" in result and roles[10].permissions.administrator
    assert c.overwrites[roles[10]].manage_channels is None
    c.overwrites[roles[10]].manage_channels = False
    assert "Не завершено" in await execute(bot, i, True, 2)
    assert c.overwrites[roles[10]].manage_channels is False
    c.overwrites[roles[10]].manage_channels = None
    await execute(bot, i, True, 3)
    assert c.overwrites[roles[10]].manage_channels
    assert (await state(bot))["guard_state"] == "idle"
