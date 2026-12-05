import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest

from eventops.access import staff_channel
from eventops.bot import EventBot
from eventops.config import Config
from eventops.db import Database
from eventops.domain import UserError
from eventops.factions import (
    ASSIGN,
    COLOR,
    INVITE,
    REMOVE,
    TRANSFER,
    change,
    create,
    member_departed,
    save_template,
)
from eventops.feedback_setup import validate_channels
from eventops.migrations import MIGRATIONS
from eventops.profiles import Profiles
from eventops.settings import load_settings
from eventops.setup_wizard import SetupWizard


async def test_private_channel_allows_extra_roles_and_members():
    everyone = discord.Object(1)
    guild = SimpleNamespace(default_role=everyone, me=discord.Object(2))
    channel = Mock(spec=discord.TextChannel, id=3)
    channel.overwrites = {discord.Object(14): discord.PermissionOverwrite(view_channel=True)}
    channel.permissions_for.side_effect = lambda target: discord.Permissions(
        view_channel=target != everyone
    )
    forum = Mock(spec=discord.ForumChannel, id=4)
    forum.flags.require_tag = False
    forum.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True, send_messages_in_threads=True
    )
    guild.get_channel = {3: channel, 4: forum}.get
    bot = SimpleNamespace(config=SimpleNamespace(organizer_role_id=8))
    assert staff_channel(guild, channel, 8)
    validate_channels(guild, bot, 4, 3, None)
    channel.permissions_for.side_effect = lambda _: discord.Permissions(view_channel=True)
    with pytest.raises(UserError, match="закрытом канале"):
        validate_channels(guild, bot, 4, 3, None)


async def test_rolling_star_limits_are_atomic_and_expire_at_exact_boundary(db):
    profiles = Profiles(db, None, ZoneInfo("UTC"))
    now = 2_000_000_000
    results = await asyncio.gather(
        *(profiles.star(uid, 7, "Звезда", now=now) for uid in range(10, 16)), return_exceptions=True
    )
    assert sum(isinstance(r, UserError) for r in results) == 1
    assert len(await db.rows("SELECT id FROM kudos")) == 5
    assert len(await db.rows("SELECT id FROM jobs WHERE kind='star'")) == 5
    recipient = (await db.one("SELECT user_id FROM kudos LIMIT 1"))["user_id"]
    await profiles.star(recipient, 8, "От другого", now=now)
    with pytest.raises(UserError, match="24 часа"):
        await profiles.star(99, 7, "Рано", now=now + 86400 - 1)
    await profiles.star(99, 7, "Через сутки", now=now + 86400)
    with pytest.raises(UserError, match="72 часа"):
        await profiles.star(recipient, 7, "Рано", now=now + 3 * 86400 - 1)
    await profiles.star(recipient, 7, "Через трое суток", now=now + 3 * 86400)


async def test_faction_exclusivity_delegation_and_disband(db):
    first = await create(db, 1, "Клуб", "1")
    second = await create(db, 2, "Команда", "2")
    await change(db, first, 1, "invite", 3)
    await change(db, second, 2, "invite", 3)
    results = await asyncio.gather(
        change(db, first, 3, "accept"), change(db, second, 3, "accept"), return_exceptions=True
    )
    assert sum(isinstance(r, UserError) for r in results) == 1
    row = await db.one("SELECT faction_id FROM faction_members WHERE user_id=3")
    fid = row["faction_id"]
    owner = 1 if fid == first else 2
    with pytest.raises(UserError):
        await create(db, 3, "Ещё клуб", "3")
    delegate = await save_template(db, fid, owner, "Координатор", ASSIGN | INVITE)
    limited = await save_template(db, fid, owner, "Приём", INVITE)
    transfer = await save_template(db, fid, owner, "Заместитель", TRANSFER | REMOVE | COLOR)
    with pytest.raises(UserError):
        await save_template(db, fid, owner, "Четвёртый", INVITE)
    await change(db, fid, owner, "rank", 3, delegate)
    await change(db, fid, 3, "invite", 4)
    await change(db, fid, 4, "accept")
    with pytest.raises(UserError):
        await change(db, fid, 3, "rank", 4, transfer)
    with pytest.raises(UserError):
        await change(db, fid, 3, "transfer", 4)
    await change(db, fid, 3, "rank", 4, limited)
    await change(db, fid, owner, "delete_template", value=limited)
    assert (await db.one("SELECT template_id FROM faction_members WHERE user_id=4"))[
        "template_id"
    ] is None
    await change(db, fid, owner, "rank", 3, transfer)
    await change(db, fid, 3, "transfer", 4)
    await member_departed(db, 4)
    assert (
        await db.one(
            "SELECT user_id FROM faction_members WHERE faction_id=? AND rank='owner'", (fid,)
        )
    )["user_id"] == 3
    await member_departed(db, owner)
    await change(db, fid, 3, "leave")
    assert not await db.rows("SELECT 1 FROM faction_members WHERE faction_id=?", (fid,))
    assert await create(db, 3, "Клуб" if fid == first else "Команда", "1") != fid


async def test_upgrade_351_preserves_star_ids_and_resolves_legacy_factions(tmp_path, monkeypatch):
    db = Database(tmp_path / "previous.sqlite3")
    with monkeypatch.context() as legacy:
        for version in list(MIGRATIONS):
            if version >= 30502:
                legacy.delitem(MIGRATIONS, version)
        await db.open()
    try:
        await db.write(
            "INSERT INTO characters(id,user_id,name,name_key,emoji,story) "
            "VALUES(7,42,'Лиса','лиса','🦊','Следопыт')"
        )
        for i in (1, 2):
            await db.write(
                "INSERT INTO factions(id,name,name_key,color,marker) VALUES(?,?,?,1,?)",
                (i, str(i), str(i), f"marker{i}"),
            )
        for row in [(1, 7, "member"), (2, 7, "owner"), (1, 8, "leader"), (1, 9, "recruit")]:
            await db.write("INSERT INTO faction_members VALUES(?,?,?)", row)
        await db.write(
            "INSERT INTO kudos(rowid,user_id,author_id,day,message,created) "
            "VALUES(81,8,7,'2026-12-01','Спасибо',1000)"
        )
    finally:
        await db.close()
    await db.open()
    try:
        assert await db.one("SELECT story,quote,status FROM characters WHERE id=7") == {
            "story": "Следопыт",
            "quote": "",
            "status": "alive",
        }
        assert await db.one("SELECT id,message FROM kudos") == {"id": 81, "message": "Спасибо"}
        assert await db.rows("SELECT faction_id FROM faction_members WHERE user_id=7") == [
            {"faction_id": 2}
        ]
        assert await db.one(
            "SELECT faction_id,rank FROM prior_faction_memberships WHERE user_id=7"
        ) == {"faction_id": 1, "rank": "member"}
        assert await db.one(
            "SELECT user_id FROM faction_members WHERE faction_id=1 AND rank='owner'"
        ) == {"user_id": 8}
        assert await db.one("SELECT flags FROM faction_templates WHERE faction_id=1") == {
            "flags": INVITE
        }
        assert await db.one("SELECT 1 FROM faction_sync WHERE faction_id=1 AND user_id=7")
        assert not await db.rows("PRAGMA foreign_key_check")
    finally:
        await db.close()


async def test_setup_command_and_help_follow_curator_role_after_restart(tmp_path):
    cfg = Config("fake", 1, 0, 9, ZoneInfo("UTC"), tmp_path / "test.sqlite3")
    bot = EventBot(cfg)
    await bot.db.open()
    guild = SimpleNamespace(id=1, owner_id=22)
    role = Mock(spec=discord.Role, id=17, managed=False)
    role.is_default.return_value = False
    org = Mock(spec=discord.Role, id=9, managed=False)
    org.is_default.return_value = False
    guild.get_role = {17: role, 9: org}.get
    user = Mock(spec=discord.Member, id=20, roles=[], bot=False)
    it = SimpleNamespace(
        user=user,
        guild=guild,
        guild_id=1,
        response=SimpleNamespace(
            defer=AsyncMock(), send_message=AsyncMock(), edit_message=AsyncMock()
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    try:
        group = bot.tree.get_command("орг")
        setup = group.get_command("джул")
        assert await setup._check_can_run(it)
        await bot.tree.get_command("помощь").callback(it)
        help_view = it.response.send_message.await_args.kwargs["view"]
        entry = next(
            c for c in help_view.children if getattr(c, "label", None) == "Настройка Julian"
        )
        await entry.callback(it)
        stale = it.response.edit_message.await_args.kwargs["view"]
        assert isinstance(stale, SetupWizard)
        await setup.callback(it, куратор=role)
        confirm = it.followup.send.await_args.kwargs["view"]
        await confirm.confirm.callback(it)
        assert bot.config.setup_role_id == 17
        with pytest.raises(UserError, match="Куратор"):
            stale.check(it)
        with pytest.raises(discord.app_commands.CheckFailure):
            await setup._check_can_run(it)
        user.roles = [role]
        assert await setup._check_can_run(it)
        with pytest.raises(discord.app_commands.CheckFailure):
            await group.get_command("панель")._check_can_run(it)
        user.id = guild.owner_id
        user.roles = [org]
        assert await group.get_command("панель")._check_can_run(it)
        with pytest.raises(discord.app_commands.CheckFailure):
            await setup._check_can_run(it)
    finally:
        await bot.close()
    restarted = EventBot(cfg)
    await restarted.db.open()
    try:
        await load_settings(restarted)
        assert restarted.config.setup_role_id == 17
    finally:
        await restarted.close()


async def test_direct_message_auto_reply_only_to_people():
    message = SimpleNamespace(
        guild=None,
        author=SimpleNamespace(bot=False),
        type=discord.MessageType.default,
        channel=SimpleNamespace(send=AsyncMock()),
    )
    await EventBot.on_message(None, message)
    assert "Я пока не читаю обращения" in message.channel.send.await_args.args[0]
    message.author.bot = True
    await EventBot.on_message(None, message)
    message.author.bot = False
    message.guild = object()
    await EventBot.on_message(None, message)
    message.channel.send.assert_awaited_once()


async def test_star_command_prompts_first_and_cancellation_does_not_spend_quota(tmp_path):
    bot = EventBot(Config("fake", 1, 0, 0, ZoneInfo("UTC"), tmp_path / "test.sqlite3"))
    await bot.db.open()
    actor = SimpleNamespace(id=12, bot=False)
    target = SimpleNamespace(id=14, bot=False, mention="<@14>")
    guild = SimpleNamespace(id=1, fetch_member=AsyncMock(return_value=target))
    interaction = SimpleNamespace(
        user=actor,
        guild=guild,
        guild_id=1,
        response=SimpleNamespace(
            send_message=AsyncMock(), defer=AsyncMock(), edit_message=AsyncMock()
        ),
        edit_original_response=AsyncMock(),
    )
    try:
        cmd = bot.tree.get_command("профиль").get_command("звезда")

        async def open_view():
            await cmd.callback(interaction, target, "Спасибо")
            preview = interaction.response.send_message.await_args
            assert "24 часа" in preview.args[0] and "72 часа" in preview.args[0]
            return preview.kwargs["view"]

        canceled = await open_view()
        await canceled.cancel.callback(interaction)
        with pytest.raises(UserError):
            await canceled.confirm.callback(interaction)
        assert not await bot.db.rows("SELECT id FROM kudos")
        approved = await open_view()
        interaction.user = target
        with pytest.raises(UserError):
            await approved.confirm.callback(interaction)
        interaction.user = actor
        await approved.confirm.callback(interaction)
        with pytest.raises(UserError):
            await approved.confirm.callback(interaction)
        assert len(await bot.db.rows("SELECT id FROM kudos")) == 1
    finally:
        await bot.close()
