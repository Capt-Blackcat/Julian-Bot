from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.modmail import FIRST_NOTICE, Modmail, support_forum


def message(mid, author, channel, *, guild=None, content="Текст", attachments=()):
    return SimpleNamespace(
        id=mid,
        guild=guild,
        author=author,
        channel=channel,
        content=content,
        attachments=attachments,
        type=discord.MessageType.default,
        webhook_id=None,
    )


@pytest.fixture
async def mail(db):
    guild = Mock(spec=discord.Guild, id=1)
    forum = Mock(spec=discord.ForumChannel, id=10)
    forum.flags = SimpleNamespace(require_tag=False)
    forum.permissions_for.side_effect = lambda who: (
        discord.Permissions.none() if who == guild.default_role else discord.Permissions.all()
    )
    guild.get_channel.side_effect = lambda cid: forum if cid == forum.id else None
    guild.active_threads = AsyncMock(return_value=[])
    member = Mock(id=20, bot=False, display_name="Игрок", roles=[], send=AsyncMock())
    staff = Mock(id=21, bot=False, roles=[discord.Object(id=30)])
    users = {u.id: u for u in (member, staff)}
    guild.fetch_member.side_effect = users.__getitem__
    thread = Mock(spec=discord.Thread, id=11, parent_id=10, archived=False, owner_id=99)
    thread.name = "Игрок · 20"
    thread.edit.return_value = thread
    forum.create_thread.return_value = SimpleNamespace(thread=thread)
    bot = SimpleNamespace(
        db=db,
        config=SimpleNamespace(guild_id=1, modmail_enabled=True),
        get_guild=lambda _: guild,
        fetch_channel=AsyncMock(return_value=thread),
        user=discord.Object(id=99),
    )
    await db.write("UPDATE instance SET support_forum_id=10,support_roles='[30]'")
    return bot, guild, forum, thread, member, staff


async def test_dm_resume_and_recreate_thread(mail):
    import asyncio

    bot, guild, forum, thread, member, _ = mail
    dm = SimpleNamespace(send=AsyncMock())
    file = Mock()
    attachment = Mock(to_file=AsyncMock(return_value=file))
    first = message(101, member, dm, attachments=[attachment])
    service = Modmail(bot)
    await asyncio.gather(service.on_message(first), service.on_message(first))
    assert dm.send.await_args.args == (FIRST_NOTICE,)
    assert forum.create_thread.await_args.kwargs["name"] == "Игрок · 20"
    assert thread.send.await_args.kwargs["files"] == [file]
    assert not thread.send.await_args.kwargs["allowed_mentions"].everyone

    thread.archived = True
    restarted = Modmail(bot)
    await restarted.on_message(first)
    await restarted.on_message(message(102, member, dm))
    thread.edit.assert_awaited_once_with(archived=False)
    assert thread.send.await_count == 2
    forum.create_thread.assert_awaited_once()
    dm.send.assert_awaited_once()

    bot.fetch_channel.side_effect = discord.NotFound(Mock(status=404, reason="gone"), "gone")
    await restarted.on_message(message(103, member, dm))
    assert forum.create_thread.await_count == 2
    assert thread.send.await_count == 3


async def test_recovers_thread_created_before_receipt_was_saved(mail):
    bot, guild, forum, thread, member, _ = mail
    await bot.db.write("INSERT INTO support_threads(user_id,forum_id,notified) VALUES(20,10,1)")
    guild.active_threads.return_value = [thread]
    await Modmail(bot).on_message(message(104, member, SimpleNamespace(send=AsyncMock())))
    forum.create_thread.assert_not_awaited()
    thread.send.assert_awaited_once()
    assert (await bot.db.one("SELECT thread_id FROM support_threads"))["thread_id"] == thread.id


async def test_reply_roles_notes_closed_dm_and_duplicates(mail):
    bot, guild, forum, thread, member, staff = mail
    await bot.db.write(
        "INSERT INTO support_threads(user_id,forum_id,thread_id,notified) VALUES(20,10,11,1)"
    )
    service = Modmail(bot)
    await service.on_message(message(201, staff, thread, guild=guild, content=" // внутренняя"))
    await service.on_message(message(202, member, thread, guild=guild))
    staff.bot = True
    await service.on_message(message(203, staff, thread, guild=guild))
    staff.bot = False
    member.send.assert_not_awaited()

    reply = message(204, staff, thread, guild=guild)
    await service.on_message(reply)
    await Modmail(bot).on_message(reply)
    member.send.assert_awaited_once()

    member.send.side_effect = discord.Forbidden(Mock(status=403, reason="closed"), "closed")
    await service.on_message(message(205, staff, thread, guild=guild))
    assert "Ответ не доставлен" in thread.send.await_args.args[0]

    forum.permissions_for.side_effect = None
    forum.permissions_for.return_value = discord.Permissions.all()
    assert support_forum(guild, forum.id) is None
    await service.on_message(message(206, staff, thread, guild=guild))
    assert member.send.await_count == 2
