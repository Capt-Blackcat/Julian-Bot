import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest

from eventops.bot import EventBot
from eventops.community import grant_notice
from eventops.community_ui import entry_view
from eventops.config import Config
from eventops.dashboard import OrganizerDashboard
from eventops.db import Database
from eventops.domain import UserError
from eventops.migrations import MIGRATIONS
from eventops.notifications import Notifier, event_offsets
from eventops.task_dm import MemberTask
from eventops.timezones import timezone
from eventops.workspace import MyWorkspace


def test_timezone_and_multiple_intervals():
    equal = {
        "Europe/Moscow": ("Europe/Moscow", "Moscow", "Москва", "MSK"),
        "Europe/Berlin": ("Berlin", "Берлин"),
        "Europe/Amsterdam": ("Amsterdam", "Амстердам"),
        "Asia/Yerevan": ("Yerevan", "Ереван"),
        "America/New_York": ("New York", "Нью-Йорк"),
        "Asia/Tokyo": ("Asia/Tokyo",),
    }
    for canonical, aliases in equal.items():
        assert all(timezone(alias).key == canonical for alias in aliases)
    with pytest.raises(ValueError, match="Europe/Moscow.*MSK"):
        timezone("Europa/Mosca")
    assert event_offsets("20 мин, 1 неделю, 2 дня, 20 мин") == [20, 2880, 10080]
    assert event_offsets("1, 2", "нед") == [10080, 20160]
    with pytest.raises(UserError, match="Пример"):
        event_offsets("15 вторников")
    with pytest.raises(UserError, match="365"):
        event_offsets("500 дней")


async def test_slash_and_stale_admin_controls_recheck_current_role(tmp_path):
    bot = EventBot(Config("fake", 7, 0, 30, ZoneInfo("UTC"), tmp_path / "julian.db"))
    await bot.db.open()
    user = Mock(spec=discord.Member, id=43, bot=False, roles=[SimpleNamespace(id=30)])
    user.guild_permissions = discord.Permissions(administrator=True)
    guild = SimpleNamespace(
        id=7, owner_id=42, unavailable=False, fetch_member=AsyncMock(return_value=user)
    )
    bot.get_guild = lambda _: guild
    interaction = SimpleNamespace(
        client=bot,
        guild=guild,
        guild_id=7,
        created_at=discord.utils.utcnow(),
        user=user,
        response=SimpleNamespace(
            defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    try:
        adm = bot.tree.get_command("с")
        mine = bot.tree.get_command("я")
        await mine.callback(interaction)
        reply = interaction.followup.send.await_args.kwargs
        assert isinstance(reply["view"], MyWorkspace)
        assert reply["view"].section == "task"
        await adm.get_command("панель").callback(interaction)
        panel = interaction.followup.send.await_args.kwargs["view"]
        assert isinstance(panel, OrganizerDashboard)
        assert panel.to_components()
        payload = adm.to_dict(bot.tree)
        assert payload["default_member_permissions"] == 0

        for command in adm.walk_commands():
            if isinstance(command, discord.app_commands.Command):
                assert all(p.description != "…" for p in command.parameters), command.name
        assert bot.tree.get_command("адм") is None
        events_link = panel.children[0]
        guild.owner_id = user.id
        user.roles = []
        for command in adm.walk_commands():
            if isinstance(command, discord.app_commands.Command):
                if command.qualified_name.startswith("с сервис ") or command.qualified_name in {
                    "с джул",
                    "с событие настройки_поста",
                    "с напоминания настроить",
                    "с напоминания отключить",
                }:
                    assert await command._check_can_run(interaction)
                else:
                    with pytest.raises(discord.app_commands.CheckFailure):
                        await command._check_can_run(interaction)
        assert not await panel.interaction_check(interaction)
        with pytest.raises(UserError):
            await events_link.callback(interaction)
        suggest = adm.get_command("событие").get_command("открыть")._params["событие"].autocomplete
        assert not await suggest(interaction, "")
        await mine.callback(interaction)
        assert not interaction.followup.send.await_args.kwargs["view"].admin
        interaction.guild_id = None
        attendance = entry_view(1, ("attendance", "Явка")).children[0]
        with pytest.raises(UserError, match="роль организатора"):
            await attendance.open_entry(interaction)
        guild.fetch_member.assert_awaited_with(43)
        group = await bot.planner.add_group("Служебное", "ADM", actor=42)
        event_id = await bot.planner.create_event(
            "Закрытое название", None, None, None, 42, 42, group_id=group["id"], description="Цель"
        )
        task_id = await bot.planner.add_task(event_id, "Моя задача", 43, None, None, 42)
        task = MemberTask(bot, 7, 43, task_id)
        rendered = await task.render()
        assert "Моя задача" in rendered.title and "Закрытое название" not in rendered.description
        with pytest.raises(UserError):
            await task.admin_check(interaction)
    finally:
        await bot.close()


async def test_reminder_inheritance_override_and_change_notice(db, planner):
    now = 2_000_000_000
    due = now + 8 * 86400
    event_id = await planner.sync_native(
        {"id": 700, "title": "Событие", "starts": due, "ends": due + 300, "status": "scheduled"}
    )
    await db.write("INSERT INTO role_events VALUES(700,'scheduled',?)", (due + 300,))
    await db.write("INSERT INTO interests(event_id,user_id) VALUES(700,43)")
    group_id = (await planner.event(event_id))["group_ids"]
    await db.write(
        "INSERT INTO group_event_reminders VALUES(?,'discord',11,'[30, 1440]',NULL,1)",
        (json.loads(group_id)[0],),
    )
    text_channel = Mock(spec=discord.TextChannel, type=discord.ChannelType.text, send=AsyncMock())
    text_channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True
    )
    role = Mock(spec=discord.Role, id=6, mention="<@&6>", mentionable=True)
    guild = SimpleNamespace(
        id=1,
        unavailable=False,
        me=object(),
        get_member=lambda _: None,
        fetch_member=AsyncMock(
            return_value=Mock(
                spec=discord.Member,
                id=43,
                bot=False,
                roles=[SimpleNamespace(id=6)],
                send=AsyncMock(),
            )
        ),
        get_channel=lambda _: text_channel,
        get_role=lambda _: role,
    )
    notifier = Notifier(
        SimpleNamespace(
            db=db, config=SimpleNamespace(guild_id=1, event_role_id=6), get_guild=lambda _: guild
        )
    )
    assert await notifier.subscription_offsets(700, now=now) == [30, 1440]
    await planner.set_event_reminders(event_id, 42, [20, 10080])
    await planner.set_event_reminders(event_id, 42, [10080, 20])
    assert await notifier.subscription_offsets(700, now=now) == [20, 10080]
    assert await notifier.subscription_offsets(700, now=due - 3600) == [20]
    await notifier.process(now=due - 7 * 86400)
    await notifier.process(now=due - 7 * 86400 + 1)
    text_channel.send.assert_awaited_once()
    guild.fetch_member.return_value.send.assert_awaited_once()
    await db.write("INSERT INTO muted_event_reminders VALUES(700,43)")
    await notifier.process(now=due - 20 * 60)
    guild.fetch_member.return_value.send.assert_awaited_once()
    content = grant_notice({"score": 70, "strikes": 0, "blocked_until": None}, [20, 10080])
    assert content.startswith("Роль участника выдана. 🟢 Репутация: хорошая · баланс 70")
    assert "За 1 неделю, 20 минут вас уведомят" in content
    await planner.set_event_reminders(event_id, 42, None)
    assert await notifier.subscription_offsets(700, now=now) == [30, 1440]
    await planner.sync_native(
        {
            "id": 700,
            "title": "Новое название",
            "starts": due,
            "ends": due + 300,
            "status": "scheduled",
        }
    )
    await planner.cancel_event(event_id, 42)
    await planner.cancel_event(event_id, 42)
    jobs = await db.rows("SELECT kind,user_id,data FROM jobs ORDER BY id")
    assert [(r["kind"], r["user_id"]) for r in jobs] == [("event_edited", 43)] * 3 + [
        ("event_cancelled", 43)
    ]
    assert json.loads(jobs[-1]["data"])["title"] == "Новое название"


async def test_upgrade_331_keeps_events_and_inherits_group_rules(tmp_path, monkeypatch):
    legacy = Database(tmp_path / "old.sqlite")
    with monkeypatch.context() as legacy_schema:
        legacy_schema.delitem(MIGRATIONS, 30400)
        for version in list(MIGRATIONS):
            if version >= 30401:
                legacy_schema.delitem(MIGRATIONS, version)
        await legacy.open()
    try:
        assert (await legacy.one("PRAGMA user_version"))["user_version"] == 30301
        await legacy.write(
            "INSERT INTO groups(id,name,name_key,side) VALUES(8,'Клуб','клуб','MEM')"
        )
        await legacy.write("INSERT INTO events(id,title,open_end) VALUES(4,'Вечер',1)")
        await legacy.write("INSERT INTO event_groups VALUES(4,8)")
        await legacy.write("INSERT INTO announcement_defaults VALUES(1,11,7)")
        await legacy.write("INSERT INTO event_announcements VALUES(99,4,11,7,'failed',235,3)")
        await legacy.write("INSERT INTO reminder_settings VALUES('discord',11,'[30]',7,NULL)")
        await legacy.write("INSERT INTO event_closures(event_id,frozen_at) VALUES(4,1)")
        await legacy.write("INSERT INTO group_event_reminders VALUES(8,'internal',11,'[60]',NULL)")
    finally:
        await legacy.close()
    await legacy.open()
    try:
        assert (await legacy.one("PRAGMA user_version"))["user_version"] == max(MIGRATIONS)
        assert await legacy.one("SELECT title,reminder_offsets FROM events WHERE id=4") == {
            "title": "Вечер",
            "reminder_offsets": None,
        }
        assert await legacy.one("SELECT offsets,send_dm FROM group_event_reminders") == {
            "offsets": "[60]",
            "send_dm": 0,
        }
        assert await legacy.one("SELECT role_id,send_dm FROM reminder_settings") == {
            "role_id": 7,
            "send_dm": 1,
        }
        assert await legacy.one("SELECT * FROM announcement_defaults") == {
            "id": 1,
            "channel_id": 11,
            "role_id": 7,
        }
        assert await legacy.one("SELECT status,next_attempt,attempts FROM event_announcements") == {
            "status": "failed",
            "next_attempt": 235,
            "attempts": 3,
        }
        assert (
            len(
                json.loads(
                    (await legacy.one("SELECT criteria FROM review_forms WHERE event_id=4"))[
                        "criteria"
                    ]
                )
            )
            == 5
        )
        assert not await legacy.rows("PRAGMA foreign_key_check")
    finally:
        await legacy.close()


async def test_custom_discord_reminders_fall_back_to_current_subscriber_dm(db, planner):
    now = 2_000_000_000
    due = now + 1200
    event_id = await planner.sync_native(
        {"id": 701, "title": "Событие", "starts": due, "ends": due + 300, "status": "scheduled"}
    )
    await db.write("INSERT INTO role_events VALUES(701,'scheduled',?)", (due + 300,))
    await planner.set_event_reminders(event_id, 42, [20, 10])
    await db.write("INSERT INTO interests(event_id,user_id) VALUES(701,43)")
    member = Mock(
        spec=discord.Member, bot=False, id=43, roles=[SimpleNamespace(id=6)], send=AsyncMock()
    )
    guild = SimpleNamespace(
        id=1,
        unavailable=False,
        get_member=lambda _: None,
        fetch_member=AsyncMock(return_value=member),
    )
    notifier = Notifier(
        SimpleNamespace(
            db=db, config=SimpleNamespace(guild_id=1, event_role_id=6), get_guild=lambda _: guild
        )
    )
    assert await notifier.subscription_offsets(701, now=now - 1) == [10, 20]
    await notifier.process(now=now)
    await notifier.process(now=now + 1)
    member.send.assert_awaited_once()
    assert "discord.com/events/1/701" in member.send.await_args.args[0]
    await db.write("DELETE FROM interests WHERE event_id=701")
    await notifier.process(now=due - 600)
    assert member.send.await_count == 1


async def test_personal_overview_context_menu_and_finish_lookup(tmp_path):
    from eventops.domain import task_code
    from eventops.moderation_ui import CasePanel

    bot = EventBot(Config("fake", 7, 0, 30, ZoneInfo("UTC"), tmp_path / "julian.db"))
    await bot.db.open()
    actor = Mock(spec=discord.Member, id=40, bot=False, roles=[SimpleNamespace(id=30)])
    member = Mock(spec=discord.Member, id=41, bot=False, roles=[])
    guild = SimpleNamespace(
        id=7,
        owner_id=42,
        unavailable=False,
        fetch_member=AsyncMock(return_value=actor),
        get_member={40: actor, 41: member}.get,
    )
    bot.get_guild = lambda _: guild
    i = SimpleNamespace(
        client=bot, guild=guild, guild_id=7, user=actor, response=AsyncMock(), followup=AsyncMock()
    )
    try:
        await bot.planner.add_group("События", "MEM", actor=40)
        await bot.planner.create_event(
            "Делегировано", None, None, "События", 41, 40, description="Встреча"
        )
        eid = await bot.planner.create_event(
            "Моя встреча", None, None, "События", 40, 41, description="Встреча"
        )
        from eventops.ui import EventsView, TaskView

        projects = bot.tree.get_command("с").get_command("проекты")
        await bot.planner.add_group("Разработка", "ADM", actor=40)
        pid = await bot.planner.create_event(
            "Переезд", None, None, "Разработка", 40, 40, project=True, description="Этапы"
        )
        choices = await projects._params["проект"].autocomplete(i, "пере")
        assert choices[0].value == f"#{pid}"
        await projects.callback(i, choices[0].value)
        assert i.followup.send.await_args.kwargs["view"].event_id == pid
        catalog = bot.tree.get_command("с").get_command("события")
        await catalog.callback(i, "встреч")
        card = i.followup.send.await_args.kwargs["view"]
        assert isinstance(card, TaskView) and card.event_id == eid
        await catalog.callback(i, "")
        assert isinstance(i.followup.send.await_args.kwargs["view"], EventsView)
        view = MyWorkspace(bot, 40, admin=True)
        text = str((await view.render()).to_dict())
        assert "Делегировано" not in text and "Моя встреча" not in text
        view.section = "event"
        assert "Моя встреча" in str((await view.render()).to_dict())
        view.section, view.relation = "event", "delegated"
        assert "Делегировано" in str((await view.render()).to_dict())
        await bot.planner.edit_event(eid, 40, state="done")
        entry = next(r for r in await bot.planner.all_events() if r["id"] == eid)
        command = bot.tree.get_command("с").get_command("событие").get_command("завершить")
        suggest = command._params["событие"].autocomplete
        for query in [str(eid), task_code(entry, "MEM"), "моя встреча"]:
            assert (await suggest(i, query))[0].value == str(eid)
            await command.callback(i, query)
            assert i.followup.send.await_args.kwargs["view"].event["id"] == eid
        menu = bot.tree.get_command("Репутация", type=discord.AppCommandType.user)
        await menu.callback(i, member)
        reply = i.followup.send.await_args.kwargs
        assert reply["ephemeral"] and isinstance(reply["view"], CasePanel)
        actor.roles = []
        assert not await suggest(i, "")
        with pytest.raises(UserError):
            await menu.callback(i, member)
    finally:
        await bot.db.close()
