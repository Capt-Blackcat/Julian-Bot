import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
from zoneinfo import ZoneInfo

import discord
import pytest

from eventops.attendance import DAY, Attendance, calculate_reputation
from eventops.commands import install_commands
from eventops.community import Community, private_log, review_questions
from eventops.community_ui import FeedbackForm, ProfileView, entry_view
from eventops.deliveries import install_delivery, process_delivery
from eventops.domain import UserError
from eventops.feedback_setup import CriteriaForm
from eventops.notifications import Notifier
from eventops.roles import RoleSync


def history(*events):
    return [{"happened_at": day * DAY, "status": status} for day, status in events]


def test_reputation_replays_a_month_of_strikes_and_keeps_a_fixed_restriction():
    state = calculate_reputation(history((1, "absent"), (10, "absent")), 10 * DAY)
    assert (state.score, state.strikes, state.blocked_until) == (-2, 2, None)
    marks = history((1, "absent"), (10, "absent"), (15, "absent"), (16, "absent"), (18, "present"))
    state = calculate_reputation(marks, 18 * DAY)
    assert (state.score, state.strikes, state.blocked_until) == (-3, 3, 35 * DAY)
    after = calculate_reputation(marks, 36 * DAY)
    assert (after.strikes, after.blocked_until) == (3, None)
    after_month = calculate_reputation(marks, 46 * DAY)
    assert (after_month.score, after_month.strikes, after_month.blocked_until) == (-3, 0, None)
    long_window = calculate_reputation(history((1, "absent"), (32, "absent")), 33 * DAY)
    assert (long_window.strikes, long_window.blocked_until) == (1, None)


def test_attendance_can_cancel_a_past_strike_but_cannot_bank_credit():
    marks = history((1, "present"), (3, "absent"), (6, "present"), (7, "absent"))
    state = calculate_reputation(marks, 7 * DAY)
    assert (state.score, state.strikes) == (0, 1)
    reset = {"created": 7 * DAY, "manual_until": None}
    state = calculate_reputation(marks, 7 * DAY, reset=reset)
    assert (state.score, state.strikes) == (0, 0)


async def test_close_once_and_correct_an_excused_absence(db, planner):
    attendance = Attendance(db)
    for i in range(3):
        event_id = await planner.create_event(
            f"Ивент {i}", None, None, "Ивент", None, 1, description="Описание"
        )
        await planner.edit_event(event_id, 1, state="done")
        await attendance.close(event_id, None, 1, {42, 43}, {42}, now=(i + 1) * DAY)
    state = await attendance.reputation(42, now=3 * DAY)
    assert state["blocked_until"] is None and state["access"] == "approval"
    assert state["strikes"] == 3 and state["score"] == 25
    assert (await attendance.reputation(43, now=3 * DAY))["score"] == 79
    with pytest.raises(UserError, match="уже записана"):
        await attendance.close(event_id, None, 1, {42, 43}, {42}, now=3 * DAY)
    await attendance.correct(event_id, 42, 1, "excused", "Болезнь", now=4 * DAY)
    current = await attendance.reputation(42, now=4 * DAY)
    assert (current["score"], current["strikes"], current["blocked_until"]) == (45, 2, None)
    rows = await db.rows("SELECT user_id,data FROM jobs WHERE kind='attendance_dm' AND user_id=42")
    assert [json.loads(row["data"])["mark"] for row in rows] == [
        "absent",
        "absent",
        "absent",
        "excused",
    ]
    with closing(sqlite3.connect(db.path)) as separate:
        assert separate.execute("SELECT count(*) FROM attendance").fetchone()[0] == 6
    assert [row["name"] for row in await db.rows("PRAGMA database_list") if row["file"]] == ["main"]


def person(user_id):
    return Mock(
        spec=discord.Member,
        bot=False,
        id=user_id,
        display_name=f"Игрок {user_id}",
        roles=[],
        guild_permissions=discord.Permissions.none(),
        send=AsyncMock(),
        add_roles=AsyncMock(),
        remove_roles=AsyncMock(),
    )


def channel_mock(channel_type, channel_id, perms):
    return Mock(
        spec=channel_type,
        id=channel_id,
        type=discord.ChannelType.text,
        permissions_for=Mock(return_value=perms),
        send=AsyncMock(),
    )


@pytest.fixture
async def community_env(db, planner):
    await db.write(
        "UPDATE instance SET review_criteria=? WHERE id=1",
        (json.dumps(["Общая", "Техника", "Сюжет", "Маппинг", "Организация"]),),
    )
    owner, member, second = person(42), person(43), person(44)
    owner.roles = [SimpleNamespace(id=3)]
    me = person(50)
    default = Mock(spec=discord.Role, id=1)
    perms = discord.Permissions(
        view_channel=True,
        send_messages=True,
        send_messages_in_threads=True,
        create_public_threads=True,
        embed_links=True,
    )
    log_channel = channel_mock(discord.TextChannel, 10, perms)
    log_channel.overwrites = {}
    log_channel.permissions_for.side_effect = lambda target: (
        discord.Permissions.none() if target.id == default.id else perms
    )
    forum = channel_mock(discord.ForumChannel, 11, perms)
    forum.flags = SimpleNamespace(require_tag=False)
    forum.available_tags = []
    thread = channel_mock(discord.Thread, 12, perms)
    thread.type = discord.ChannelType.public_thread
    forum.create_thread = AsyncMock(return_value=SimpleNamespace(thread=thread))
    public = channel_mock(discord.TextChannel, 13, perms)
    members = {item.id: item for item in (owner, member, second, me)}
    channels = {item.id: item for item in (log_channel, forum, public)}
    guild = SimpleNamespace(
        id=1,
        owner_id=42,
        unavailable=False,
        default_role=default,
        me=me,
        emojis=[],
        members=list(members.values()),
        get_member=members.get,
        fetch_member=AsyncMock(side_effect=members.get),
        get_channel=channels.get,
        get_thread={12: thread}.get,
        get_channel_or_thread=(channels | {12: thread}).get,
    )
    bot = SimpleNamespace(
        db=db,
        planner=planner,
        config=SimpleNamespace(
            guild_id=1, event_role_id=2, organizer_role_id=3, timezone=ZoneInfo("Europe/Moscow")
        ),
        get_guild=lambda _: guild,
    )
    bot.roles = RoleSync(bot)
    bot.community = Community(bot)
    return bot, guild, owner, member, second, log_channel, forum, thread, public


async def test_feedback_invites_only_confirmed_attendees(community_env, eid):
    bot, _, owner, attendee, absentee, *_ = community_env
    await bot.db.write(
        "INSERT INTO settings(id,restriction_role,feedback_channel,feedback_log) VALUES(1,6,11,10)"
    )
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.roles.attendance.close(
        eid, None, owner.id, {absentee.id}, {absentee.id}, {attendee.id}
    )
    await bot.community.open_discussion(bot.get_guild(1), eid)
    invites = await bot.db.rows("SELECT user_id FROM jobs WHERE kind='review_dm'")
    assert invites == [{"user_id": attendee.id}]
    with pytest.raises(UserError, match="только участникам"):
        await bot.community.feedback(eid, absentee.id, True, [5] * 5, "")


async def test_anonymous_feedback_only_posts_after_private_log(community_env, eid):
    bot, guild, owner, member, other, log_channel, forum, thread, _ = community_env
    service = bot.community
    await bot.db.write(
        "INSERT INTO settings(id,restriction_role,feedback_channel,feedback_log)VALUES(1,6,11,10)"
    )
    service.restriction_role = Mock()
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.roles.attendance.close(eid, None, owner.id, set(), set(), {member.id})
    await service.process()
    forum.create_thread.assert_awaited_once()
    assert forum.create_thread.await_args.kwargs["name"] == "Закрытый турнир"
    assert (await service.review_info(eid))["feedback_thread"] == thread.id
    await service.process()
    review = next(call for call in member.send.await_args_list if call.kwargs.get("view"))
    assert (
        "Как прошло событие? Открой форму и поделись впечатлениями. Можно скрыть имя в обсуждении."
    ) == review.kwargs["embed"].description
    other.send.assert_not_awaited()
    with pytest.raises(UserError, match="только участникам"):
        await service.feedback(eid, other.id, True, [5] * 5, "")
    with pytest.raises(UserError, match="1 до 5"):
        await service.feedback(eid, member.id, True, [9] * 5, "")
    await service.feedback(eid, member.id, True, [5, 3, 4, 2, 1], "Проверка @everyone")
    with pytest.raises(UserError, match="уже принят"):
        await service.feedback(eid, member.id, True, [5] * 5, "")
    # Accidentally opening the log stops both the audit and public publication.
    log_channel.permissions_for.side_effect = None
    assert not private_log(guild, log_channel, bot.config.organizer_role_id)
    await service.process()
    thread.send.assert_not_awaited()
    log_channel.send.assert_not_awaited()

    log_channel.permissions_for.side_effect = lambda target: (
        discord.Permissions.none()
        if target.id == guild.default_role.id
        else discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
    )
    await bot.db.write("UPDATE jobs SET retry_at=0 WHERE kind='review_log'")
    await service.process()
    log_channel.send.assert_awaited_once()
    assert f"<@{member.id}>" in log_channel.send.await_args.kwargs["embed"].description
    thread.send.assert_not_awaited()
    await service.process()
    post = thread.send.await_args.kwargs
    assert post["embed"].title is None
    assert "Аноним" in post["embed"].description
    assert f"<@{member.id}>" not in post["embed"].description
    assert "Маппинг** · 2/5" in post["embed"].description
    assert post["allowed_mentions"].to_dict()["parse"] == []
    forum.create_thread.assert_awaited_once()
    assert (await service.review_info(eid))["posted"] == 1


async def test_feedback_edit_preserves_anonymity_and_edits_one_message(community_env, eid):
    bot, _, owner, member, _, log_channel, _, thread, _ = community_env
    service = bot.community
    service.restriction_role = Mock()
    await bot.db.write(
        "INSERT INTO settings(id,restriction_role,feedback_channel,feedback_log) VALUES(1,6,11,10)"
    )
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.roles.attendance.close(eid, None, owner.id, set(), set(), {member.id})
    await service.process()
    thread.send.return_value = SimpleNamespace(id=77)
    msg = SimpleNamespace(edit=AsyncMock())
    thread.get_partial_message.return_value = msg
    await service.feedback(eid, member.id, True, [5] * 5, "До")
    await service.process()
    await service.process()
    await service.feedback(eid, member.id, True, [4] * 5, "После", revision=1)
    with pytest.raises(UserError, match="Отзыв изменился"):
        await service.feedback(eid, member.id, True, [3] * 5, "Старый", revision=1)
    await service.process()
    assert "До правки" in str(log_channel.send.await_args.kwargs["embed"].to_dict())
    await service.process()
    thread.send.assert_awaited_once()
    thread.get_partial_message.assert_called_once_with(77)
    edited = msg.edit.await_args.kwargs["embed"].description
    assert "После" in edited and f"<@{member.id}>" not in edited


async def test_feedback_uses_five_controls_and_buttons_survive_restarts(community_env, eid):
    bot = community_env[0]
    form = FeedbackForm(
        bot, eid, 43, criteria=["Общая", "Техника", "Сюжет", "Маппинг", "Организация"]
    )

    fields = form.to_dict()["components"]
    assert len(fields) == 5
    assert all(
        [o["value"] for o in field["component"]["options"]] == list("12345") for field in fields
    )
    entry = entry_view(eid, ("feedback", "Отзыв"))
    custom_id = entry.to_components()[0]["components"][0]["custom_id"]
    assert custom_id == f"julian:community:feedback:{eid}"


async def test_task_dm_goes_to_new_assignees_once(community_env, eid):
    bot, guild, owner, member, second, *_ = community_env
    tid = await bot.planner.add_task(
        eid,
        "Написать сюжет",
        [member.id, second.id],
        None,
        None,
        owner.id,
        description="Подготовить черновик к встрече",
    )
    await bot.planner.change_task(tid, owner.id, owner=[member.id])
    await bot.community.process_tasks(guild)
    second.send.assert_not_awaited()
    embed = member.send.await_args.kwargs["embed"]
    assert embed.description == "Подготовить черновик к встрече"
    assert any(field.name == "Кто назначил" and field.value == "<@42>" for field in embed.fields)
    await bot.planner.change_task(tid, owner.id, owner=[member.id, second.id])
    await bot.community.process_tasks(guild)
    await bot.community.process_tasks(guild)
    assert member.send.await_count == second.send.await_count == 1


async def test_profile_counts_selection_achievements_and_daily_stars(community_env, eid):
    bot, _, owner, member, second, *_ = community_env
    profiles = bot.community.profiles
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.community.attendance.close(eid, None, owner.id, set(), set(), {member.id})
    await profiles.event_credit(eid, member.id, "mapper", owner.id, present=True)
    await profiles.character(member.id, "Смотрящий", "🦇", "Знает город.")
    await profiles.achievement("Бессонный маппер", "🌙", owner.id)
    await profiles.grant("Бессонный маппер", member.id, owner.id)
    await profiles.star(member.id, owner.id, "Отличная карта")
    await profiles.star(second.id, owner.id, "Другой отзыв")
    with pytest.raises(UserError, match="72 часа"):
        await profiles.star(member.id, owner.id, "Ещё звезда")
    snapshot = await profiles.snapshot(member.id)
    assert snapshot["counts"]["player"] == snapshot["counts"]["mapper"] == 1
    assert snapshot["events"][0]["title"] == "Закрытый турнир"
    assert snapshot["characters"][0]["emoji"] == "🦇"
    assert [a["name"] for a in snapshot["achievements"]] == ["Бессонный маппер", "Закрытый турнир"]
    assert snapshot["kudos"][0]["author_id"] == owner.id
    overview = await ProfileView(bot, member.id, snapshot).render()
    assert overview.title == "👤 Профиль участника"
    for value in ("Смотрящий", "Бессонный маппер", "Отличная карта", snapshot["labels"]["mapper"]):
        assert value in str(overview.to_dict())
    import json

    from eventops.profile_layout import DEFAULT_SECTIONS, select_fields

    large = dict(
        snapshot, kudos=[dict(snapshot["kudos"][0], message=str(n) + "а" * 300) for n in range(40)]
    )
    shared = select_fields(large, [(name, []) for name in DEFAULT_SECTIONS])
    card_id = await profiles.make_public_card(shared)
    saved = json.loads(
        (await bot.db.one("SELECT snapshot FROM public_cards WHERE id=?", (card_id,)))["snapshot"]
    )
    assert len(saved["kudos"]) == 40
    view = ProfileView(bot, member.id, saved)
    for page in range(10):
        view.profile_page = page
        embed = await view.render()
        assert len(embed) <= 6000 and all(len(f.value) <= 1024 for f in embed.fields)
        if "39ааа" in str(embed.to_dict()):
            break
    else:
        pytest.fail("Last star missing")
    group_id = snapshot["all_groups"][0][0]
    await profiles.groups(member.id, [group_id], [], all_groups=[group_id])
    hidden = await profiles.snapshot(member.id)
    assert not hidden["events"] and hidden["counts"]["mapper"] == 1
    await profiles.correct_stat(eid, member.id, "player", owner.id, False, "Дубль отчёта")
    assert (await profiles.snapshot(member.id))["counts"]["player"] == 0
    assert (await bot.community.attendance.reputation(member.id))["score"] == 73


async def test_archiving_group_and_event_preserves_attendance_achievement(community_env, eid):
    bot, _, owner, member, *_ = community_env
    (original_group,) = await bot.planner.event_group_ids(eid)
    extra_group = await bot.planner.add_group("Архивный турнир", "MEM", actor=owner.id)
    await bot.planner.change_event_groups(eid, owner.id, add=(extra_group["id"],))
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.community.attendance.close(eid, None, owner.id, set(), set(), {member.id})
    await bot.planner.delete_group(original_group, actor=owner.id)
    intermediate = await bot.community.profiles.snapshot(member.id)
    assert [a["id"] for a in intermediate["achievements"]] == [-eid]
    await bot.planner.archive_event(eid, owner.id)
    final = await bot.community.profiles.snapshot(member.id)
    assert not final["events"]
    assert final["achievements"] == intermediate["achievements"]


async def test_support_settings_reject_public_forum_and_save_roles(community_env):
    from eventops.config import Config
    from eventops.setup_wizard import CHANNELS, SetupWizard, SupportForm

    bot, guild, owner, _, _, _, forum, *_ = community_env
    bot.config = Config("fake", guild.id, 0, 0, ZoneInfo("UTC"), bot.db.path, modmail_enabled=True)
    role = discord.Object(id=30)
    guild.get_role = {role.id: role}.get
    wizard = SetupWizard(bot, owner.id)
    wizard.step = CHANNELS
    await wizard.render()
    modal = SupportForm(wizard)
    click = SimpleNamespace(
        user=owner,
        guild=guild,
        guild_id=guild.id,
        response=AsyncMock(),
        edit_original_response=AsyncMock(),
    )
    forum.permissions_for.return_value = discord.Permissions.all()
    with (
        patch.object(
            discord.ui.ChannelSelect, "values", new_callable=PropertyMock, return_value=[forum]
        ),
        patch.object(
            discord.ui.RoleSelect, "values", new_callable=PropertyMock, return_value=[role]
        ),
    ):
        with pytest.raises(UserError, match="закрытый форум"):
            await modal.on_submit(click)
        forum.permissions_for.side_effect = lambda who: (
            discord.Permissions.none() if who == guild.default_role else discord.Permissions.all()
        )
        await modal.on_submit(click)
    saved = await bot.db.one("SELECT support_forum_id,support_roles FROM instance")
    assert saved == {"support_forum_id": forum.id, "support_roles": "[30]"}
    assert role.id in bot.protected_role_ids


async def test_profile_share_requires_owner_and_uses_original_channel(community_env):
    bot, _, owner, member, other, *_, channel = community_env
    profiles = bot.community.profiles
    request_id = await profiles.request(member.id, owner.id, channel.id)
    await bot.community.process()
    owner.send.assert_awaited_once()
    channel.send.assert_not_awaited()
    with pytest.raises(UserError, match="закрыт или устарел"):
        await profiles.answer(request_id, other.id, consent=True, card=99)
    card_id = await profiles.make_public_card(await profiles.snapshot(owner.id))
    await profiles.character(owner.id, "Новая тайна", "🦇", "Вне опубликованного снимка.")
    await profiles.answer(request_id, owner.id, consent=True, card=card_id)
    with pytest.raises(UserError, match="закрыт или устарел"):
        await profiles.answer(
            request_id, owner.id, consent=True, snapshot=await profiles.snapshot(owner.id)
        )
    assert len(await bot.db.rows("SELECT id FROM public_cards")) == 1
    await bot.community.process()
    channel.send.assert_awaited_once()
    post = channel.send.await_args.kwargs
    assert f"<@{member.id}>" in post["content"]
    assert post["allowed_mentions"].to_dict()["users"] == [member.id]
    assert "Новая тайна" not in str(post["embed"].to_dict())
    assert all(not field.name.endswith("Персонажи") for field in post["embed"].fields)


async def test_manual_stat_command_and_moderation_check_current_permissions(community_env, eid):
    bot, guild, owner, member, *_ = community_env
    tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    bot.tree = tree
    install_commands(bot)
    interaction = SimpleNamespace(
        user=member,
        guild=guild,
        guild_id=1,
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    member.roles = [SimpleNamespace(id=3)]
    member.guild_permissions = discord.Permissions(administrator=True)
    command = tree.get_command("с").get_command("сервис").get_command("правка_статы")
    with pytest.raises(UserError, match="только владельцу"):
        await command.callback(interaction, eid, member, "player", True, "Проверка")
    from eventops.moderation_ui import AttendanceTools, PlayerCatalog

    panel = AttendanceTools(PlayerCatalog(bot, member.id, moderation=False), owner.id)
    await panel.check(interaction)
    member.roles = []
    with pytest.raises(UserError, match="роль организатора"):
        await panel.check(interaction)


async def test_expired_restriction_is_not_consumed_by_profile_view(db):
    attendance = Attendance(db)
    past = int(time.time()) - 2 * DAY
    await attendance.reset(32, 42, 1, "Правка", now=past)
    assert (await attendance.reputation(32))["blocked_until"] is None
    assert await attendance.refresh_expired(int(time.time()))
    assert not await attendance.refresh_expired(int(time.time()))
    messages = await db.rows("SELECT key FROM jobs WHERE kind='reputation_dm' ORDER BY id")
    assert not messages


async def test_restriction_marker_is_removed_after_expiry(community_env):
    bot, guild, owner, member, *_ = community_env
    service = bot.community
    role = SimpleNamespace(id=6)
    service.restriction_role = Mock(return_value=role)
    guild.get_role = {6: role}.get
    await bot.db.write(
        "INSERT INTO settings(id,restriction_role,feedback_channel,feedback_log)VALUES(1,6,11,10)"
    )
    now = int(time.time())
    await service.attendance.reset(member.id, owner.id, 14, "Проверка", now=now)
    await service.sync_restriction_roles(guild, now)
    member.add_roles.assert_awaited_once()
    member.roles = [role]
    later = now + 14 * DAY
    assert await service.attendance.refresh_expired(later)
    await service.sync_restriction_roles(guild, later)
    member.remove_roles.assert_awaited_once()
    assert not (await service.attendance.reputation(member.id, now=later))["applied_role"]


async def test_character_quota_survives_deletion_and_normalizes_names(community_env):
    bot, *_ = community_env
    service = bot.community.profiles
    await service.character(42, " Café ", "⭐", "Первый")
    with pytest.raises(UserError, match="уже есть"):
        await service.character(42, "CAFE\u0301", "⭐", "")
    await service.character(42, "Луна", "🌙", "")
    await service.remove_character(42, "café")
    with pytest.raises(UserError, match="двух персонажей"):
        await service.character(42, "Солнце", "⭐", "")
    await service.character(42, "Ночь", "🌙", "", edit="Луна")
    assert [r["name"] for r in (await service.snapshot(42))["characters"]] == ["Ночь"]


async def test_interest_dm_reports_actual_event_reminders(community_env):
    bot, _, owner, member, *_ = community_env
    bot.notifier = Notifier(bot)
    start = int(time.time()) + 3 * DAY
    event_id = await bot.planner.sync_native(
        {"id": 810, "title": "Вечер", "starts": start, "ends": start + 300, "status": "scheduled"}
    )
    await bot.db.write("INSERT INTO role_events VALUES(810,'scheduled',?)", (start + 300,))
    await bot.db.write("INSERT INTO interests(event_id,user_id) VALUES(810,?)", (member.id,))
    await bot.planner.set_event_reminders(event_id, owner.id, [45, 2880])
    member.roles = [SimpleNamespace(id=bot.config.event_role_id)]
    job = {"kind": "interest_dm", "subject_id": 810}
    payload = {"granted": True, "blocked_until": None}
    await bot.community.send_dm(member, job, payload)
    embed = member.send.await_args.kwargs["embed"]
    assert embed.title == "Вечер"
    assert "Роль участника выдана. 🟢 Репутация: хорошая" in embed.description
    assert "За 2 дня, 45 минут вас уведомят" in embed.description
    assert "Ивентовый" not in embed.description


@pytest.mark.parametrize("names", [[], ["Материалы", "Организация"]])
async def test_custom_rubric_is_frozen_for_open_discussions(community_env, eid, names):
    bot, guild, owner, member, *_ = community_env
    setup = CriteriaForm(bot, owner.id, [])
    setup.names._value = "\n".join(names)
    interaction = SimpleNamespace(guild=guild, guild_id=guild.id, user=owner, response=AsyncMock())
    await setup.on_submit(interaction)
    await bot.db.write(
        "INSERT INTO settings(id,restriction_role,feedback_channel,feedback_log) VALUES(1,6,11,10)"
    )
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.roles.attendance.close(eid, None, owner.id, set(), set(), {member.id})
    await bot.community.open_discussion(guild, eid)
    await bot.db.write("UPDATE instance SET review_criteria='[]'")
    assert await review_questions(bot.db, eid) == names
    form = FeedbackForm(bot, eid, member.id, criteria=names)
    assert len(form.rating_inputs) == len(names)
    assert form.comment.required is (not names)
    if not names:
        with pytest.raises(UserError, match="комментарий"):
            await bot.community.feedback(eid, member.id, True, [], "")
    await bot.community.feedback(eid, member.id, True, [4] * len(names), "Спасибо")
    row = await bot.db.one("SELECT ratings,comment FROM feedback WHERE event_id=?", (eid,))
    assert json.loads(row["ratings"]) == dict.fromkeys(names, 4)
    assert row["comment"] == "Спасибо"


async def test_custom_dm_broadcast_checks_current_roles_before_sending(community_env):
    bot, guild, owner, member, other, *_ = community_env
    group = discord.app_commands.Group(name="с", description="Управление")
    install_delivery(bot, group)
    callback = group.get_command("рассылка").callback
    interaction = SimpleNamespace(
        guild=guild,
        guild_id=guild.id,
        user=owner,
        response=AsyncMock(),
        followup=AsyncMock(),
        edit_original_response=AsyncMock(),
    )
    role = SimpleNamespace(id=8, mention="<@&8>", members=[member, other])
    member.roles = other.roles = [role]

    async def queue():
        await callback(interaction, текст="Встречаемся в холле @everyone", роль=role)
        preview = interaction.followup.send.await_args.kwargs
        assert "Встречаемся" in preview["content"]
        confirm = preview["view"].confirm.callback
        await confirm(interaction)
        with pytest.raises(UserError):
            await confirm(interaction)

    await queue()
    other.roles = []
    await process_delivery(bot)
    member.send.assert_awaited_once()
    assert member.send.await_args.args[0].splitlines() == [
        "Встречаемся в холле @everyone",
        "-# Поддержка — напиши мне в ЛС",
    ]
    assert not member.send.await_args.kwargs["allowed_mentions"].everyone
    other.send.assert_not_awaited()
    await queue()
    owner.roles = []
    await process_delivery(bot)
    member.send.assert_awaited_once()


async def test_late_attendance_restarts_feedback_from_saved_template(community_env, eid):
    bot, guild, owner, member, *rest = community_env
    forum = rest[2]
    await bot.db.write("INSERT INTO feedback_template VALUES(1,11,10,NULL,'Старое название',1,0)")
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.db.write(
        "INSERT INTO event_closures(event_id,frozen_at,closed_at) "
        "VALUES(?,unixepoch(),unixepoch())",
        (eid,),
    )
    await bot.db.write(
        "INSERT INTO jobs(key,kind,subject_id,data,status,attempts) "
        "VALUES(?,'review_setup',?,'{}','blocked',6)",
        (f"review-setup:{eid}", eid),
    )
    await bot.roles.attendance.close(eid, None, owner.id, set(), set(), {member.id})
    await bot.community.process()
    assert (
        forum.create_thread.await_args.kwargs["name"]
        == (await bot.planner.event(eid))["title"][:100]
    )
    await bot.community.process()
    buttons = [
        child.item.label
        for call in member.send.await_args_list
        for child in getattr(call.kwargs.get("view"), "children", [])
    ]
    assert "Оставить отзыв" in buttons


async def test_new_task_inherits_persisted_group_reminders(db, planner, eid):
    group = await db.one("SELECT group_id FROM event_groups WHERE event_id=?", (eid,))
    await db.write(
        "UPDATE groups SET task_reminders=? WHERE id=?",
        (
            json.dumps(
                {"offsets": [60], "channel_id": 9, "user_id": None, "users": [], "role_id": None}
            ),
            group["group_id"],
        ),
    )
    task = await planner.add_task(eid, "Подготовить встречу", 42, None, None, 42)
    assert await db.one("SELECT reminder_group,reminder_mode FROM tasks WHERE id=?", (task,)) == {
        "reminder_group": group["group_id"],
        "reminder_mode": "group",
    }


async def test_character_after_review_and_corrected_attendance(community_env, eid):
    from eventops.community_ui import CharacterEditor, CommunityButton
    from eventops.recovery import apply_restore

    bot, guild, owner, member, absent, *_ = community_env
    profiles = bot.community.profiles
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.community.attendance.close(eid, None, owner.id, {absent.id}, {absent.id}, {member.id})
    await bot.db.write("UPDATE event_closures SET feedback_thread=12 WHERE event_id=?", (eid,))
    form = FeedbackForm(bot, eid, member.id, criteria=[], scores=[])
    form.identity._values = ["yes"]
    form.comment._value = "Спасибо!"
    await bot.db.write("UPDATE instance SET review_criteria='[]' WHERE id=1")
    click = SimpleNamespace(
        client=bot,
        guild=None,
        guild_id=None,
        user=member,
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    await form.on_submit(click)
    entry = click.followup.send.await_args.kwargs["view"].children[0]
    assert entry.custom_id == f"julian:community:feedback_character:{eid}"
    click.user = absent
    with pytest.raises(UserError):
        await entry.open_entry(click)
    click.user = member
    await CommunityButton(entry.item, "feedback_character", eid).open_entry(click)
    card = click.followup.send.await_args.kwargs["view"]
    editor = CharacterEditor(card, None)
    for field, value in (
        ("name", "Лиса"),
        ("emoji", "🦊"),
        ("story", "Следопыт"),
        ("quote", "Я вернусь"),
    ):
        getattr(editor, field + "_input")._value = value
    editor.status._values = ["missing"]
    await editor.on_submit(click)
    character = card.snapshot["characters"][0]
    assert (character["quote"], character["status"]) == ("Я вернусь", "missing")
    editor = CharacterEditor(card, character)
    editor.status._values = ["dead"]
    await editor.on_submit(click)
    with pytest.raises(UserError, match="воскресить"):
        await profiles.character(member.id, "Лиса", "🦊", "", edit="Лиса", status="alive")
    with pytest.raises(UserError, match="воскресить"):
        await profiles.remove_character(member.id, "Лиса")
    last = await bot.db.one("SELECT max(id) AS id FROM changes WHERE operation='character.edit'")
    with pytest.raises(UserError, match="воскресить"):
        await apply_restore(bot.db, last["id"], owner.id, "Откат статуса")
    assert not (await profiles.snapshot(absent.id))["achievements"]
    await bot.community.attendance.correct(eid, member.id, owner.id, "excused", "Исправление")
    assert not (await profiles.snapshot(member.id))["achievements"]
    with pytest.raises(UserError):
        await entry.open_entry(click)


async def test_batch_achievement_privacy_and_holders(community_env):
    from eventops.community_commands import AchievementHolders
    from eventops.dashboard import AchievementGrant

    bot, guild, admin, first, second, *_ = community_env
    service = bot.community.profiles
    aid = await service.achievement("Следопыт", "🏅", admin.id)
    award = {"id": aid, "name": "Следопыт"}
    modal = AchievementGrant(bot, admin.id, award)
    interaction = SimpleNamespace(
        user=admin,
        guild=guild,
        guild_id=guild.id,
        response=AsyncMock(),
        edit_original_response=AsyncMock(),
    )
    await service.grant("Следопыт", first.id, admin.id)
    with pytest.raises(UserError):
        await modal.on_submit(SimpleNamespace(user=second, guild=guild, guild_id=guild.id))
    # Discord resolves the selected users before dispatching the modal.
    with patch.object(
        discord.ui.UserSelect, "values", new_callable=PropertyMock, return_value=[first, second]
    ):
        await modal.on_submit(interaction)
        assert "Выдано: 1" in interaction.edit_original_response.await_args.kwargs["content"]
        await modal.on_submit(interaction)
        assert "Выдано: 0" in interaction.edit_original_response.await_args.kwargs["content"]
    jobs = await bot.db.rows("SELECT * FROM jobs WHERE kind='achievement'")
    assert len(jobs) == 2
    await bot.community.send_dm(first, jobs[0], json.loads(jobs[0]["data"]) | {"actor": admin.id})
    rendered = first.send.await_args.kwargs
    assert "Следопыт" in rendered["embed"].description
    assert (
        f"<@{admin.id}>" not in rendered["embed"].description and "Поддержка" in rendered["content"]
    )
    snapshot = await service.snapshot(first.id)
    assert "actor_id" not in snapshot["achievements"][0]
    # Historical public cards contain the actor; their renderer must hide it as well.
    snapshot["achievements"][0]["actor_id"] = admin.id
    card = ProfileView(bot, first.id, snapshot)
    card.tab, card.selected = "achievements", 0
    assert f"<@{admin.id}>" not in str((await card.render()).to_dict())
    view = AchievementHolders(bot, admin.id, aid)
    await service.grant_many("Следопыт", range(100, 125), admin.id)
    assert len((await view.render()).description.splitlines()) == 25
    view.page = 1
    assert len((await view.render()).description.splitlines()) == 2
    await service.revoke_achievement(aid, second.id, admin.id, "Исправление")
    assert await service.grant_many("Следопыт", [first.id, second.id], admin.id) == 1
    assert (
        await bot.db.one(
            "SELECT count(*) AS n FROM jobs WHERE kind='achievement' "
            "AND user_id=? AND status='queued'",
            (second.id,),
        )
    )["n"] == 1


async def test_debug_roll_call_and_private_review_without_event(community_env):
    bot, guild, actor, member, absent, log, forum, *_ = community_env
    bot.tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    install_commands(bot)
    command = bot.tree.get_command("с").get_command("сервис").get_command("тест_явки")
    i = SimpleNamespace(
        client=bot,
        guild=guild,
        guild_id=1,
        id=123,
        user=member,
        response=SimpleNamespace(
            defer=AsyncMock(), send_modal=AsyncMock(), send_message=AsyncMock()
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    with pytest.raises(UserError):
        await command.callback(i)
    i.user = actor
    await command.callback(i)
    panel = i.followup.send.await_args.kwargs["view"]
    assert panel.candidates == [actor.id]
    panel.candidates = [member.id, absent.id, actor.id]
    panel.absent = {absent.id}
    panel.excused = {actor.id}
    await panel.render()
    assert len(panel.to_components()) <= 5
    send = next(child for child in panel.children if isinstance(child, discord.ui.Button))
    await send.callback(i)
    with pytest.raises(UserError, match="уже"):
        await send.callback(i)
    await bot.db.write("UPDATE instance SET review_criteria='[]'")
    await bot.community.process()
    await bot.community.process()
    assert member.send.await_count == 1
    assert "view" not in absent.send.await_args.kwargs
    assert "view" not in actor.send.await_args.kwargs
    button = member.send.await_args.kwargs["view"].children[0]
    i.guild_id, i.guild, i.user = None, None, absent
    with pytest.raises(UserError):
        await button.open_entry(i)
    i.user = member
    await button.open_entry(i)
    form = i.response.send_modal.await_args.args[0]
    assert len(form.rating_inputs) == 5 and form.more
    for field in form.rating_inputs:
        field._values = ["4"]
    await form.on_submit(i)
    bridge = i.response.send_message.await_args.kwargs["view"]
    await bridge.children[0].callback(i)
    comment = i.response.send_modal.await_args.args[0]
    comment.identity._values = ["yes"]
    comment.comment._value = "Пример"
    await comment.on_submit(i)
    preview = i.followup.send.await_args.kwargs["embed"].description
    assert "Аноним" in preview and "Пример" in preview and "4/5" in preview
    for table in (
        "events",
        "attendance",
        "event_closures",
        "feedback",
        "reputation",
        "reputation_actions",
    ):
        assert not await bot.db.rows(f"SELECT * FROM {table}")
    forum.create_thread.assert_not_awaited()
    log.send.assert_not_awaited()
    await bot.db.write("UPDATE jobs SET data=json_set(data,'$.expires',0)")
    with pytest.raises(UserError):
        await comment.on_submit(i)


async def test_debug_dispatch_rechecks_organizer(community_env):
    bot, _, actor, member, *_ = community_env
    await bot.roles.attendance.debug_roll_call(1, actor.id, [member.id], [], [])
    actor.roles = []
    await bot.community.process()
    member.send.assert_not_awaited()
    assert (await bot.db.one("SELECT status FROM jobs"))["status"] == "skipped"


async def test_balance_survives_attendance_changes_and_reset(community_env):
    bot, guild, actor, member, *_ = community_env
    attendance = bot.roles.attendance
    uid = member.id
    for delta, reason in [(0, "Ошибка"), (1, "  "), (-10000, "Ошибка")]:
        with pytest.raises(UserError):
            await attendance.adjust_balance(uid, actor.id, delta, reason, 333)
    result = await attendance.adjust_balance(uid, actor.id, 3, "Помощь", 333)
    assert (result.score, result.strikes, result.blocked_until) == (73, 0, None)
    with pytest.raises(UserError, match="уже"):
        await attendance.adjust_balance(uid, actor.id, 3, "Помощь", 333)
    assert not await bot.db.rows("SELECT id FROM events")
    assert not await bot.db.rows("SELECT 1 FROM jobs WHERE kind='reputation_dm'")
    await bot.community.process()
    member.send.assert_not_awaited()
    eid = await bot.planner.create_event(
        "Проверка", None, None, "Ивент", None, actor.id, description="Описание"
    )
    await bot.planner.edit_event(eid, actor.id, state="done")
    await attendance.close(eid, None, actor.id, {uid}, {uid})
    result = await attendance.adjust_balance(uid, actor.id, -1, "Уточнение", 334)
    assert (result.score, result.strikes) == (62, 1)
    await attendance.correct(eid, uid, actor.id, "present", "Исправление")
    assert (await attendance.reputation(uid))["score"] == 75
    assert (await attendance.reset(uid, actor.id, 5, "Проверка")).score == 75
    result = await attendance.adjust_balance(uid, actor.id, -3, "Вычет", 335)
    assert result.score == 72 and result.blocked_until
    assert (
        len(await bot.db.rows("SELECT 1 FROM journal_outbox WHERE operation='reputation.balance'"))
        == 3
    )


async def test_balance_modal_rechecks_staff_and_target(community_env):
    from eventops.community_ui import BalanceEdit

    bot, guild, actor, member, *_ = community_env
    i = SimpleNamespace(
        user=actor,
        guild=guild,
        guild_id=1,
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    form = BalanceEdit(bot, actor.id, member.id, 123)
    form.delta._value = "−2"
    form.reason._value = "Причина"
    roles = actor.roles
    actor.roles = []
    with pytest.raises(UserError):
        await form.on_submit(i)
    actor.roles = roles
    member.bot = True
    with pytest.raises(UserError):
        await form.on_submit(i)
    member.bot = False
    await form.on_submit(i)
    assert (await bot.roles.attendance.reputation(member.id))["score"] == 70
    preview = i.followup.send.await_args.kwargs["view"]
    assert "70 → **68**" in i.followup.send.await_args.kwargs["embed"].description
    await preview.confirm.callback(i)
    assert (await bot.roles.attendance.reputation(member.id))["score"] == 68
    assert not await bot.db.rows("SELECT id FROM jobs")


async def test_external_meeting_reputation_and_corrections(community_env):
    bot, guild, actor, member, *_ = community_env
    bot.tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    install_commands(bot)
    from eventops.moderation_ui import AttendanceCorrection, AttendanceTools, PlayerCatalog

    org = bot.tree.get_command("с")
    assert org.get_command("репутация") is None
    assert org.get_command("игрок") is None
    i = SimpleNamespace(
        guild=guild,
        guild_id=guild.id,
        user=member,
        id=100,
        response=AsyncMock(),
        followup=AsyncMock(),
        edit_original_response=AsyncMock(),
    )
    corrections = AttendanceTools(PlayerCatalog(bot, actor.id), member.id)
    form = AttendanceCorrection(corrections)
    form.mark._values = ["absent"]
    form.reason._value = "Игра"
    with pytest.raises(UserError):
        await form.on_submit(i)
    i.user = actor
    await form.on_submit(i)
    with pytest.raises(UserError):
        await form.on_submit(i)
    i.id += 1
    with pytest.raises(UserError):
        await form.on_submit(i)
    form.reason._value = "Вторая игра"
    await form.on_submit(i)
    i.id += 1
    form.reason._value = "Третья игра"
    await form.on_submit(i)
    attendance = bot.roles.attendance
    state = await attendance.reputation(member.id)
    assert state["score"] == 25 and state["strikes"] == 3 and state["access"] == "approval"
    i.id += 1
    form.mark._values = ["excused"]
    form.reason._value = " ИГРА "
    await form.on_submit(i)
    state = await attendance.reputation(member.id)
    assert state["score"] == 35 and state["strikes"] == 2 and not state["blocked_until"]
    assert not await bot.db.rows("SELECT id FROM events")
    assert not await bot.db.rows("SELECT * FROM attendance")
    assert len(await bot.db.rows("SELECT id FROM manual_marks")) == 3
    assert not await bot.db.rows("SELECT id FROM jobs")
    assert "Вторая игра" in str((await corrections.render()).to_dict())
    await bot.community.process()
    member.send.assert_not_awaited()


async def test_manual_marks_replay_by_meeting_date_and_allow_missing_attendee(community_env, eid):
    bot, _, actor, member, *_ = community_env
    attendance = bot.roles.attendance
    tz = ZoneInfo("UTC")
    now = 100 * DAY + 3600
    for date in ["1970-02-31", "1970-04-12"]:
        with pytest.raises(UserError):
            await attendance.manual_mark(
                member.id, actor.id, "absent", "Игра", 42, tz, date, now=now
            )
    state = await attendance.manual_mark(
        member.id, actor.id, "absent", "Игра", 42, tz, "1970-01-01", now=now
    )
    assert state.score == 60 and state.strikes == 0
    await bot.planner.edit_event(eid, actor.id, state="done")
    await attendance.close(eid, None, actor.id, set(), set(), now=now)
    await attendance.correct(eid, member.id, actor.id, "absent", "Не был в списке", now=now)
    await attendance.correct(eid, member.id, actor.id, "absent", "Не был в списке", now=now)
    state = await attendance.reputation(member.id, now=now)
    assert state["score"] == 50 and state["strikes"] == 1
    state = await attendance.manual_mark(
        member.id, actor.id, "present", "Игра", 43, tz, "1970-04-10", now=now
    )
    assert state.score == 53 and state.strikes == 1
    assert len(await bot.db.rows("SELECT * FROM attendance")) == 1


async def test_member_guide_to_character_with_server_totem(community_env):
    bot, guild, _, member, *_ = community_env
    icon = discord.PartialEmoji(name="forest_fox", animated=True, id=123456789012345678)
    emoji = Mock(id=icon.id, available=True)
    emoji.name = icon.name
    emoji.__str__ = Mock(return_value=str(icon))
    guild.emojis = [emoji]
    bot.tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    install_commands(bot)
    i = SimpleNamespace(
        guild=guild,
        guild_id=guild.id,
        user=member,
        response=SimpleNamespace(
            defer=AsyncMock(), send_modal=AsyncMock(), send_message=AsyncMock()
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    await bot.tree.get_command("помощь").callback(i)
    payload = i.response.send_message.await_args.kwargs
    assert "/гайд" in payload["embed"].description
    await payload["view"].children[0].callback(i)

    def current():
        return i.edit_original_response.await_args.kwargs["view"]

    assert not any("организатор" in c.label.lower() for c in current().children)
    await next(c for c in current().children if c.label == "Персонажи").callback(i)
    await next(
        c for c in current().children if getattr(c, "label", "") == "Создать с эмодзи сервера"
    ).callback(i)
    picker = current()
    assert picker.to_components()[0]["components"][0]["options"][0]["emoji"]["animated"]
    select = picker.children[0]
    select._values = [str(icon.id)]
    await select.callback(i)
    form = i.response.send_modal.await_args.args[0]
    assert form.emoji_input.default == str(icon)
    form.name_input._value = "Лис"
    form.emoji_input._value = str(icon)
    form.story_input._value = "Биография героя"
    form.status._values = ["alive"]
    await form.on_submit(i)
    record = await bot.db.one("SELECT emoji,story FROM characters WHERE user_id=?", (member.id,))
    assert record == {"emoji": str(icon), "story": "Биография героя"}
    create = bot.tree.get_command("персонажи").get_command("создать")
    assert "биография" in create._params
    choices = await create._params["тотем"].autocomplete(i, "fox")
    assert choices[0].value == str(icon)


async def test_moderation_catalog_lists_historical_cases_and_filters(community_env):
    from eventops.moderation import change
    from eventops.moderation_ui import CasePanel, PlayerCatalog

    bot, _, actor, member, second, *_ = community_env
    await bot.roles.attendance.adjust_balance(member.id, actor.id, -2, "Правка", 910)
    await bot.roles.attendance.adjust_balance(member.id, actor.id, 2, "Восстановление", 911)
    key = await change(
        bot.db,
        second.id,
        actor.id,
        912,
        "create",
        "Причина",
        kind="violation",
        category="Правила чата",
    )
    await change(
        bot.db,
        second.id,
        actor.id,
        913,
        "create",
        "Причина",
        kind="warning",
        case_id=key,
        expected=912,
    )
    panel = PlayerCatalog(bot, actor.id)
    data = str((await panel.render()).to_dict())
    assert f"<@{member.id}>" in data and f"<@{second.id}>" in data
    panel.category, panel.penalty = "ПРАВИЛА ЧАТА", "warning"
    data = str((await panel.render()).to_dict())
    assert f"<@{member.id}>" not in data and f"<@{second.id}>" in data
    limited = await PlayerCatalog(bot, actor.id, moderation=False).render()
    assert f"<@{second.id}>" not in str(limited.to_dict())
    card = await CasePanel(bot, actor.id, second.id).render()
    assert "Явка" in card.description and "Правила чата" in str(card.to_dict())


async def test_contributions_batch_and_standalone_are_visible_in_main_card(community_env, eid):
    from eventops.dashboard import ContributionCatalog, ContributionRecipients, OrganizerDashboard

    bot, guild, owner, member, second, *_ = community_env
    profiles = bot.community.profiles
    await bot.planner.edit_event(eid, owner.id, state="done")
    type_id = await profiles.set_contribution_type("Ведущий", "", owner.id)
    users = [member.id, second.id, member.id]
    await profiles.set_contributions(None, users, type_id, owner.id, present=True)
    await profiles.set_contributions(eid, users, type_id, owner.id, present=True)
    view = ContributionCatalog(OrganizerDashboard(bot, owner.id))
    view.selected = type_id
    embed = await view.render()
    assert "Получатели **2** · Назначения **4**" in embed.description
    assert "Без события" in embed.fields[0].value
    assert "Назначения" not in {getattr(button, "label", None) for button in view.children}

    picker = ContributionRecipients(view, {"id": type_id, "name": "Ведущий"}, True)
    await picker.render()
    assert picker.children[0].always_search
    assert any(option.value == str(eid) for option in picker.children[0].options)
    click = SimpleNamespace(
        guild=guild,
        guild_id=guild.id,
        user=owner,
        response=AsyncMock(),
        edit_original_response=AsyncMock(),
    )
    await next(c for c in picker.children if getattr(c, "label", "") == "К виду вклада").callback(
        click
    )
    assert click.edit_original_response.await_args.kwargs["view"] is view

    await profiles.set_contributions(None, [member.id], type_id, owner.id, present=False)
    assert (await profiles.snapshot(member.id))["counts"][f"type:{type_id}"] == 1
    assert (await profiles.snapshot(second.id))["counts"][f"type:{type_id}"] == 2
    await profiles.event_credits_batch(None, [member.id], "organizer", owner.id, present=True)
    assert (await profiles.snapshot(member.id))["counts"]["organizer"] == 1


async def test_moderation_membership_filter_and_back_preserve_catalog(community_env):
    from eventops.moderation import change
    from eventops.moderation_ui import CasePanel, PlayerCatalog

    bot, guild, actor, member, second, *_ = community_env
    for uid in (member.id, second.id):
        await change(
            bot.db,
            uid,
            actor.id,
            1100 + uid,
            "create",
            "Причина",
            kind="violation",
            category="Правила чата",
        )
    original = guild.get_member
    guild.get_member = lambda uid: None if uid == second.id else original(uid)
    catalog = PlayerCatalog(bot, actor.id)
    catalog.category = "Правила чата"
    catalog.minimum = 40
    embed = await catalog.render()
    assert f"<@{member.id}>" in str(embed.to_dict())
    assert f"<@{second.id}>" not in str(embed.to_dict())

    i = SimpleNamespace(
        guild=guild,
        guild_id=guild.id,
        user=actor,
        response=AsyncMock(),
        edit_original_response=AsyncMock(),
    )
    membership = next(c for c in catalog.children if c.placeholder == "Присутствие на сервере")
    membership._values = ["departed"]
    await membership.callback(i)
    rendered = i.edit_original_response.await_args.kwargs["embed"]
    assert f"<@{second.id}>" in str(rendered.to_dict())
    assert f"<@{member.id}>" not in str(rendered.to_dict())

    entry = next(c for c in catalog.children if c.placeholder == "Открыть карточку из списка")
    entry._values = [str(second.id)]
    await entry.callback(i)
    card = i.edit_original_response.await_args.kwargs["view"]
    assert isinstance(card, CasePanel)
    assert [getattr(button, "label", None) for button in card.children][:3] == [
        "Наблюдение",
        "+ Нарушение",
        "- Нарушение",
    ]
    content = i.edit_original_response.await_args.kwargs["embed"]
    assert "Явка" in content.description
    assert any(field.name.startswith("История") for field in content.fields)
    assert "Правила чата" in str(i.edit_original_response.await_args.kwargs["embed"].to_dict())
    back = next(c for c in card.children if getattr(c, "label", None) == "К списку")
    await back.callback(i)
    assert i.edit_original_response.await_args.kwargs["view"] is catalog
    assert (catalog.membership, catalog.category, catalog.minimum) == (
        "departed",
        "Правила чата",
        40,
    )

    catalog.membership = "all"
    data = str((await catalog.render()).to_dict())
    assert f"<@{member.id}>" in data and f"<@{second.id}>" in data


async def test_violation_forms_respect_notification_checkbox(community_env):
    from eventops.moderation_ui import CaseForm, CasePanel
    from eventops.reputation_ui import load_rules

    bot, guild, actor, member, *_ = community_env
    panel = CasePanel(bot, actor.id, member.id)
    i = SimpleNamespace(
        id=5400,
        guild_id=guild.id,
        guild=guild,
        user=actor,
        response=AsyncMock(),
        followup=AsyncMock(),
        edit_original_response=AsyncMock(),
    )
    entries = await load_rules(bot.db, "violation")
    form = CaseForm(panel, "violation", None, entries=entries)
    assert len(form.children) == 5 and not form.notify.value
    form.rule._values = ["violation_1"]
    form.reason._value = "Указанная причина"
    await form.on_submit(i)
    preview = i.followup.send.await_args.kwargs
    assert any("Без сообщения" in field.value for field in preview["embed"].fields)
    await preview["view"].confirm.callback(i)
    assert not await bot.db.one(
        "SELECT id FROM jobs WHERE kind IN ('moderation_dm','reputation_digest')"
    )

    case = await bot.db.one("SELECT * FROM moderation_cases WHERE user_id=?", (member.id,))
    i.id += 1
    removal = CaseForm(panel, "void", case)
    assert not removal.notify.value
    removal.notify._value = True
    removal.reason._value = "Решение пересмотрено"
    await removal.on_submit(i)
    assert await bot.db.one(
        "SELECT id FROM moderation_cases WHERE id=? AND closed IS NOT NULL", (case["id"],)
    )
    assert (await bot.db.one("SELECT count(*) AS n FROM jobs WHERE kind='moderation_dm'"))["n"] == 1
    await bot.community.process()
    member.send.assert_awaited_once()
    content = member.send.await_args.args[0]
    assert "Нарушение снято" in content and "Решение пересмотрено" in content


async def test_award_panel_and_persistent_revocation(community_env, eid):
    from eventops.awards import AwardPeople, Awards, event_grants

    bot, guild, owner, member, *_ = community_env
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.roles.attendance.close(eid, None, owner.id, {member.id}, set())
    p = bot.community.profiles
    aid = await p.achievement("Знак", "🎯", owner.id, description="Первая победа")
    await p.grant_many("Знак", [member.id], owner.id)
    view = Awards(bot, member.id)
    data = str((await view.render()).to_dict())
    assert "Первая победа" in data and "Закрытый турнир" in data
    assert not any(getattr(c, "label", None) == "Выдать" for c in view.children)
    view = Awards(bot, owner.id, admin=True)
    view.uid = member.id
    row = await bot.db.one("SELECT * FROM award_catalog WHERE id=?", (-eid,))
    await view.render()
    assert len(view.to_components()) <= 5
    assert AwardPeople(view, row, True).to_dict()
    before = await bot.roles.attendance.reputation(member.id)
    for expected in [1, 0]:
        assert await event_grants(bot.db, -eid, [member.id], owner.id, False, "Ошибка") == expected
    assert [a["id"] for a in (await p.snapshot(member.id))["achievements"]] == [aid]
    assert (await p.snapshot(member.id))["counts"]["player"] == 1
    assert await bot.roles.attendance.reputation(member.id) == before
    owner.roles = []
    with pytest.raises(UserError):
        await view.manage(SimpleNamespace(guild=guild, guild_id=guild.id, user=owner))


async def test_backdated_marks_void_and_stats(community_env):
    from eventops.moderation_ui import attendance_stats
    from eventops.reputation import void_entry

    bot, _, owner, member, *_ = community_env
    attendance = bot.roles.attendance
    tz = bot.config.timezone
    await attendance.late_mark(member.id, owner.id, None, None, "Турнир", tz)
    with pytest.raises(UserError):
        await attendance.late_mark(member.id, owner.id, None, None, "Турнир", tz)
    await attendance.manual_mark(member.id, owner.id, "absent", "Встреча", 998, tz, notify=False)
    assert (await attendance.reputation(member.id))["score"] == 57
    for row in await bot.db.rows("SELECT id FROM reputation_actions WHERE rule_key IS NOT NULL"):
        await void_entry(bot.db, member.id, row["id"], owner.id, "Ошибка")
    assert (await attendance.reputation(member.id))["score"] == 70
    stats = await attendance_stats(bot, member.id)
    assert "неявки 0" in stats and "поздние отказы 0" in stats
    assert not await bot.db.rows("SELECT 1 FROM jobs WHERE kind LIKE '%dm'")


async def test_backdate_reprices_later_absence_and_recovers_original_rate(community_env):
    from datetime import datetime, timedelta

    from eventops.reputation import void_entry

    bot, _, actor, member, *_ = community_env
    service = bot.roles.attendance
    tz = bot.config.timezone
    yesterday = (datetime.now(tz).date() - timedelta(days=1)).isoformat()
    await service.manual_mark(member.id, actor.id, "absent", "Сегодня", 321, tz, notify=False)
    await service.manual_mark(
        member.id, actor.id, "absent", "Раньше", 322, tz, yesterday, notify=False
    )
    assert (await service.reputation(member.id))["score"] == 45
    first = await bot.db.one(
        "SELECT id FROM reputation_actions WHERE rule_key='absent_1' AND voided_at IS NULL"
    )
    await void_entry(bot.db, member.id, first["id"], actor.id, "Ошибка")
    state = await service.reputation(member.id)
    assert state["score"] == 60 and state["strikes"] == 1


async def test_interrupted_review_dm_checks_receipt(community_env, eid):
    bot, _, owner, member, *_ = community_env
    bot.user = SimpleNamespace(id=77)
    await bot.planner.edit_event(eid, owner.id, state="done")
    await bot.roles.attendance.close(eid, None, owner.id, {member.id}, set())
    job = {"kind": "review_dm", "subject_id": eid, "id": 888, "started_at": int(time.time())}

    async def history(**kwargs):
        yield SimpleNamespace(
            author=bot.user, embeds=[discord.Embed().set_footer(text=f"Julian · #{eid} · 888")]
        )

    member.history = history
    assert await bot.community.send_dm(member, job, {}) == "sent"
    member.send.assert_not_awaited()


async def test_resume_before_and_after_discord_request(tmp_path):
    from eventops.db import Database

    db = Database(tmp_path / "resume.sqlite")
    await db.open()
    try:
        for i, kind in enumerate(
            ("review_setup", "review_dm", "attendance_dm", "roll_call_dm", "roll_call")
        ):
            await db.write(
                """INSERT INTO jobs(key,kind,subject_id,data,status,started_at)
                VALUES(?,?,12,'{}','sending',?)""",
                (kind, kind, 42 if i % 2 else None),
            )
    finally:
        await db.close()
    await db.open()
    try:
        rows = await db.rows("SELECT status FROM jobs")
        assert len(rows) == 5 and all(r["status"] == "queued" for r in rows)
    finally:
        await db.close()
