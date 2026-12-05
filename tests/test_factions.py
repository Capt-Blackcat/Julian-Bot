from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from eventops.domain import UserError
from eventops.factions import INVITE, REMOVE, change, create, save_template, sync_roles


async def test_invites_ranks_transfer_and_leave(db):
    fid = await create(db, 1, "Клуб", "#3366CC")

    async def join(user):
        await change(db, fid, 1, "invite", user)
        await change(db, fid, user, "accept")

    with pytest.raises(UserError):
        await change(db, fid, 2, "accept")
    await join(2)
    await join(3)
    with pytest.raises(UserError):
        await change(db, fid, 2, "rank", 2, "leader")
    recruiter = await save_template(db, fid, 1, "Приём", INVITE)
    await change(db, fid, 1, "rank", 2, recruiter)
    await change(db, fid, 2, "invite", 4)
    with pytest.raises(UserError):
        await change(db, fid, 2, "remove", 3)
    moderator = await save_template(db, fid, 1, "Модератор", REMOVE)
    await change(db, fid, 1, "rank", 2, moderator)
    with pytest.raises(UserError):
        await change(db, fid, 4, "accept")
    await change(db, fid, 2, "remove", 3)
    with pytest.raises(UserError):
        await change(db, fid, 2, "remove", 1)
    with pytest.raises(UserError):
        await change(db, fid, 1, "leave")
    await change(db, fid, 1, "transfer", 2)
    await change(db, fid, 1, "leave")
    assert await db.rows("SELECT user_id,rank FROM faction_members") == [
        {"user_id": 2, "rank": "owner"}
    ]
    await change(db, fid, 2, "leave")
    assert not await db.rows("SELECT * FROM faction_members")
    assert not await db.rows("PRAGMA foreign_key_check")


async def test_discord_role_lifecycle_and_retry(db):
    roles = {}
    member = SimpleNamespace(roles=[])
    member.add_roles = AsyncMock(side_effect=lambda role, **kw: member.roles.append(role))
    member.remove_roles = AsyncMock(side_effect=lambda role, **kw: member.roles.remove(role))
    role = MagicMock(
        id=99, managed=False, permissions=discord.Permissions.none(), colour=discord.Colour(0)
    )
    role.__ge__.return_value = False
    role.edit = AsyncMock()
    role.delete = AsyncMock()

    def make_role(**kw):
        assert kw["permissions"].value == 0
        roles[99] = role
        return role

    guild = SimpleNamespace(
        id=1,
        unavailable=False,
        me=SimpleNamespace(top_role=object()),
        get_role=roles.get,
        create_role=AsyncMock(side_effect=make_role),
        fetch_member=AsyncMock(return_value=member),
    )
    bot = SimpleNamespace(
        db=db,
        config=SimpleNamespace(guild_id=1, event_role_id=9, organizer_role_id=8),
        get_guild=lambda _: guild,
    )
    fid = await create(db, 2, "Клуб", "255")
    await sync_roles(bot)
    await sync_roles(bot)
    guild.create_role.assert_awaited_once()
    member.add_roles.assert_awaited_once()
    assert role.edit.await_args.kwargs["colour"].value == 255
    await change(db, fid, 2, "invite", 3)
    await change(db, fid, 3, "accept")
    await change(db, fid, 3, "leave")
    await sync_roles(bot)
    member.remove_roles.assert_awaited_once()
    await change(db, fid, 2, "leave")
    await sync_roles(bot)
    role.delete.assert_awaited_once()
    assert not await db.rows("SELECT * FROM factions")
