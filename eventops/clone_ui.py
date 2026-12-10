from uuid import uuid4

import discord

from .bot_feedback import interaction_text
from .cloning import ClonePlan, apply_clone, preview_clone
from .domain import UserError
from .select_search import SearchableModal, SearchableSelect
from .ui import (
    SafeView,
    TaskSettings,
    TaskView,
    consume_confirmation,
    error_reply,
    escaped,
    require_organizer,
)

OPTIONS = {
    "children": "Задачи и подзадачи",
    "dependencies": "Внутренние зависимости",
    "dates": "Даты и дедлайны",
    "people": "Ответственные",
    "reminders": "Настройки напоминаний",
}


async def authorize(card, interaction):
    if interaction.guild_id is None and hasattr(card, "admin_check"):
        await card.admin_check(interaction)
    else:
        require_organizer(card.bot, interaction, user_id=card.user_id)


async def open_clone(interaction, card, kind):
    await authorize(card, interaction)
    if kind == "event":
        source = await card.bot.planner.event(card.event_id)
        if not source:
            raise UserError("Событие удалено.")
        destination = ", ".join(
            map(str, sorted(await card.bot.planner.event_group_ids(card.event_id)))
        )
    else:
        source = await card.load_task()
        destination = str(source["event_id"])
    await interaction.response.send_modal(CloneForm(card, kind, source, destination))


class CloneForm(SearchableModal):
    def __init__(self, card, kind, source, destination):
        from .domain import ENTRY_NAMES, entry_kind

        name = ENTRY_NAMES[entry_kind(source)] if kind == "event" else "задачу"
        super().__init__(title=f"Копировать {name}")
        self.card, self.kind, self.source = card, kind, source["id"]
        limit = 120 if kind == "event" else 160
        self.name = discord.ui.TextInput(
            placeholder="Название новой копии",
            default=("Копия · " + source["title"])[:limit],
            max_length=limit,
        )
        self.destination = discord.ui.TextInput(
            default=destination,
            max_length=250,
            placeholder="Например, 2, 5" if kind == "event" else "Номер проекта, мита или события",
        )
        self.options = SearchableSelect(
            min_values=0,
            max_values=len(OPTIONS),
            required=False,
            options=[
                discord.SelectOption(label=label, value=key) for key, label in OPTIONS.items()
            ],
        )
        self.add_item(discord.ui.Label(text="Название копии", component=self.name))
        self.add_item(
            discord.ui.Label(
                text="ID групп через запятую" if kind == "event" else "ID карточки назначения",
                component=self.destination,
            )
        )
        if kind == "task":
            self.parent = discord.ui.TextInput(
                required=False, max_length=19, placeholder="Например, 7"
            )
            self.add_item(
                discord.ui.Label(
                    text="ID родителя или пусто для корневой задачи", component=self.parent
                )
            )
        self.add_item(discord.ui.Label(text="Что перенести", component=self.options))

    async def search_access(self, interaction):
        await authorize(self.card, interaction)

    async def on_submit(self, interaction):
        card = self.card
        await authorize(card, interaction)
        try:
            ids = [int(x.strip()) for x in str(self.destination).split(",")]
            if self.kind == "task" and len(ids) != 1 or any(not 0 < x < 2**63 for x in ids):
                raise ValueError
            parent = (
                int(str(self.parent)) if self.kind == "task" and str(self.parent).strip() else None
            )
            if parent is not None and not 0 < parent < 2**63:
                raise ValueError
        except ValueError as exc:
            raise UserError("Укажи положительные числовые ID.") from exc
        plan = ClonePlan(
            self.kind,
            self.source,
            str(self.name),
            groups=tuple(ids) if self.kind == "event" else (),
            destination=ids[0] if self.kind == "task" else None,
            parent=parent,
            **{key: True for key in self.options.values},
        )
        await interaction.response.defer(ephemeral=True)
        preview = await preview_clone(card.bot.db, plan)
        target = (
            ", ".join(escaped(n) for n in preview["groups"])
            if self.kind == "event"
            else f"карточка #{plan.destination}, родитель {parent or 'нет'}"
        )
        picked = ", ".join(OPTIONS[k] for k in self.options.values) or "только название и описание"
        content = (
            f"**{escaped(plan.title)}** · {'В планах' if self.kind == 'event' else 'В очереди'}\n"
            f"Назначение · {target}\n"
            f"Переносятся · {picked}\nЗадач в копии · {preview['tasks']}. "
            f"Внешних зависимостей пропущено · {preview['external']}."
        )
        if plan.people:
            content += "\nНовым ответственным по задачам придёт уведомление."
        view = ConfirmClone(card, plan, preview["fingerprint"])
        await interaction.followup.send(
            interaction_text(interaction, content),
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class ConfirmClone(SafeView):
    def __init__(self, card, plan, signature):
        super().__init__(card.bot, card.user_id)
        self.card = card
        self.plan, self.signature, self.token = plan, signature, uuid4().hex

    async def interaction_check(self, interaction):
        try:
            await authorize(self.card, interaction)
        except UserError as exc:
            await error_reply(interaction, exc)
            return False
        return True

    @discord.ui.button(label="Создать копию", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        await authorize(self.card, interaction)
        if not await consume_confirmation(self, interaction):
            return
        result = await apply_clone(self.bot.db, self.plan, self.user_id, self.token, self.signature)
        view = (
            TaskView(self.bot, self.user_id, result)
            if self.plan.kind == "event"
            else TaskSettings(self.bot, self.user_id, result)
        )
        if interaction.guild_id is None:
            from .task_dm import MemberTask

            view = MemberTask(self.bot, self.bot.config.guild_id, self.user_id, result)
        await interaction.edit_original_response(
            content=interaction_text(interaction), embed=await view.render(), view=view
        )
