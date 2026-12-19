from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from eventops.domain import UserError
from eventops.queue_ui import DeliveryQueue
from eventops.select_search import MORE, SEARCH, SearchableModal, SearchableSelect
from eventops.ui import SafeView


def interaction():
    member = Mock(spec=discord.Member, id=42, bot=False, roles=[SimpleNamespace(id=30)])
    response = AsyncMock()
    response.is_done = Mock(return_value=False)
    return SimpleNamespace(
        guild=SimpleNamespace(id=1, owner_id=99),
        guild_id=1,
        user=member,
        response=response,
    )


async def test_search_across_picker_pages_and_rechecks_view_access():
    click = interaction()
    bot = SimpleNamespace(config=SimpleNamespace(guild_id=1, organizer_role_id=30))
    panel = SafeView(bot, 42)
    options = [discord.SelectOption(label=f"Задача {i}", value=str(i)) for i in range(25)]
    options.append(discord.SelectOption(label="Сводка с ёлкой", value="25"))
    select = SearchableSelect(options=options[:25], search_options=options)
    panel.add_item(select)
    payload = select.to_component_dict()["options"]
    assert len(payload) == 25 and payload[-1]["value"] == MORE
    select._values = [SEARCH]
    assert not await select.interaction_check(click)
    form = click.response.send_modal.await_args.args[0]
    form.query._value = "елкой"
    await form.on_submit(click)
    assert [option["value"] for option in select.to_component_dict()["options"]] == ["25", SEARCH]
    open_result = AsyncMock()
    select.navigate(open_result)
    await form.on_submit(click)
    open_result.assert_awaited_once_with(click, "25")
    click.user.roles = []
    click.response.edit_message.reset_mock()
    await form.on_submit(click)
    click.response.edit_message.assert_not_awaited()
    open_result.assert_awaited_once()


async def test_modal_search_preserves_text_and_calls_submit_only_after_choice():
    class Edit(SearchableModal, title="Правка"):
        async def on_submit(self, interaction):
            saved.append((str(self.note), self.mode.values[0]))

    click = interaction()
    saved = []
    form = Edit()
    form.note = discord.ui.TextInput(label="Описание")
    form.mode = SearchableSelect(
        options=[
            discord.SelectOption(label="Завершить", value="done"),
            discord.SelectOption(label="Отменить", value="cancel"),
            *[discord.SelectOption(label=f"Вариант {i}") for i in range(8)],
        ]
    )
    form.add_item(form.note)
    form.add_item(discord.ui.Label(text="Что сделать", component=form.mode))
    form.note._value = "Важное описание"
    form.mode._values = [SEARCH]
    assert not await form.interaction_check(click)
    pending = click.response.send_message.await_args.kwargs["view"]
    assert not saved
    await pending.query.callback(click)
    query = click.response.send_modal.await_args.args[0]
    query.query._value = "завер"
    await query.on_submit(click)
    await pending.resume.callback(click)
    resumed = click.response.send_modal.await_args.args[0]
    assert form.note.default == "Важное описание"
    assert [option["value"] for option in form.mode.to_component_dict()["options"]] == [
        "done",
        SEARCH,
    ]
    form.mode._values = ["done"]
    assert await resumed.interaction_check(click)
    await resumed.on_submit(click)
    assert saved == [("Важное описание", "done")]


async def test_delivery_queue_defaults_to_pending_and_filters_sent(db):
    await db.write(
        "INSERT INTO deliveries(operation,actor_id,kind,target,data,status) "
        "VALUES('example',42,'dm',43,'{}','queued')"
    )
    await db.write(
        "INSERT INTO jobs(key,kind,subject_id,data,status) VALUES('secret','star',42,'{}','sent')"
    )
    bot = SimpleNamespace(db=db, config=SimpleNamespace(guild_id=1, organizer_role_id=30))
    click = interaction()
    panel = DeliveryQueue(bot, 42)
    embed = await panel.render()
    assert [field.name for field in embed.fields] == ["Сообщение #1"]
    picker = panel.children[0]
    picker._values = ["sent"]
    click.user.roles = []
    with pytest.raises(UserError):
        await picker.callback(click)
    click.user.roles = [SimpleNamespace(id=30)]
    await picker.callback(click)
    embed = click.response.edit_message.await_args.kwargs["embed"]
    assert [field.name for field in embed.fields] == ["Сообщество #1"]
    assert "secret" not in str(embed.to_dict())
