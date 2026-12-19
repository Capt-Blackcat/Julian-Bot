"""Search for Discord string-select options with an explicit text prompt."""

import re
from uuid import uuid4

import discord

from .domain import UserError

SEARCH = "__julian_search__"
MORE = "__julian_more__"


def search_key(text):
    return " ".join(re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")))


class SearchableSelect(discord.ui.Select):
    def __init__(self, *, search_options=None, always_search=False, **options):
        super().__init__(**options)
        self.search_options = list(search_options) if search_options is not None else None
        self.open_result = None
        self.always_search = always_search
        self.query = ""
        self.page = 0

    def navigate(self, open_result):
        """Opt in only for navigation, never for form fields or mutations."""
        self.open_result = open_result

        async def choose(interaction):
            await open_result(interaction, self.values[0])

        self.callback = choose

    def _refresh_component(self, component):
        # The message only contains the visible page and its navigation entries.
        # Keep the complete set of options owned by this view.
        pass

    def matches(self):
        terms = search_key(self.query).split()
        choices = self.search_options if self.query and self.search_options else self.options
        return [
            option
            for option in choices
            if all(
                word in search_key(f"{option.label} {option.description or ''} {option.value}")
                for word in terms
            )
        ]

    def shown(self):
        matches = self.matches()
        size = 23 if len(matches) > 24 else 24
        page = self.page % max(1, (len(matches) + size - 1) // size)
        return matches[page * size : (page + 1) * size]

    @property
    def values(self):
        values = super().values
        if self.max_values == 1 or set(values).intersection({SEARCH, MORE}):
            return values
        visible = {option.value for option in self.shown()}
        retained = [
            option.value
            for option in self.options
            if option.default and option.value not in visible
        ]
        return [*values, *retained]

    def to_component_dict(self):
        data = super().to_component_dict()
        if not self.always_search and len(self.search_options or self.options) <= 8:
            return data
        items = [option.to_dict() for option in self.shown()]
        items.append(
            discord.SelectOption(label="Поиск по списку…", emoji="🔎", value=SEARCH).to_dict()
        )
        if len(self.matches()) > 24:
            items.append(discord.SelectOption(label="Следующие варианты", value=MORE).to_dict())
        data["options"] = items
        data["max_values"] = min(self.max_values, len(items))
        return data

    async def interaction_check(self, interaction):
        if not set(self.values).intersection({SEARCH, MORE}):
            return True
        view = self.view
        if await view.interaction_check(interaction):
            if MORE in self.values and SEARCH not in self.values:
                self.page += 1
                await interaction.response.edit_message(view=view)
            else:

                async def apply(submit, query):
                    if view.is_finished() or self not in view.children:
                        raise UserError("Список уже изменился. Открой поиск заново.")
                    if await view.interaction_check(submit):
                        previous = self.query, self.page
                        self.query, self.page = query, 0
                        matches = self.matches()
                        if query.strip() and self.open_result and len(matches) == 1:
                            await self.open_result(submit, matches[0].value)
                            return
                        if not matches:
                            self.query, self.page = previous
                            await submit.response.send_message("Совпадений нет.", ephemeral=True)
                            return
                        await submit.response.edit_message(view=view)

                await interaction.response.send_modal(OptionQuery(apply))
        return False


class OptionQuery(discord.ui.Modal, title="Поиск по списку"):
    query = discord.ui.TextInput(
        label="Слово или номер",
        placeholder="Пустое поле покажет все варианты",
        required=False,
        max_length=80,
    )

    def __init__(self, apply):
        super().__init__(timeout=300)
        self.apply = apply

    async def on_submit(self, interaction):
        await self.apply(interaction, str(self.query).strip())

    async def on_error(self, interaction, error):
        from .ui import error_reply

        await error_reply(interaction, error)


def preserve_input(item):
    if isinstance(item, discord.ui.TextInput):
        item.default = str(item)
    elif isinstance(item, SearchableSelect):
        values = set(item.values)
        if values.intersection({SEARCH, MORE}):
            return
        if values or not item.required:
            for option in item.options:
                option.default = option.value in values
    elif isinstance(
        item,
        (
            discord.ui.ChannelSelect,
            discord.ui.RoleSelect,
            discord.ui.UserSelect,
            discord.ui.MentionableSelect,
        ),
    ):

        def kind(value):
            if isinstance(item, discord.ui.ChannelSelect):
                return discord.SelectDefaultValueType.channel
            if isinstance(item, discord.ui.RoleSelect) or isinstance(value, discord.Role):
                return discord.SelectDefaultValueType.role
            return discord.SelectDefaultValueType.user

        item.default_values = [
            discord.SelectDefaultValue(id=value.id, type=kind(value)) for value in item.values
        ]


class SearchableModal(discord.ui.Modal):
    async def search_access(self, interaction):
        """Overridden by forms with access rules beyond the Discord modal session."""

    async def interaction_check(self, interaction):
        search = next(
            (
                item
                for item in self.walk_children()
                if isinstance(item, SearchableSelect)
                and set(item.values).intersection({SEARCH, MORE})
            ),
            None,
        )
        if search is None:
            return True
        await self.search_access(interaction)
        more = MORE in search.values and SEARCH not in search.values
        if more:
            search.page += 1
        for item in self.walk_children():
            preserve_input(item)
        form = self.form if isinstance(self, ResumedForm) else self
        pending = ModalSearch(form, search, interaction.user.id, interaction.guild_id, more=more)
        await interaction.response.send_message(pending.prompt, view=pending, ephemeral=True)
        self.stop()
        return False


class ResumedForm(SearchableModal):
    def __init__(self, form, owner, guild_id):
        super().__init__(title=form.title, custom_id=uuid4().hex, timeout=form.timeout)
        self.form, self.owner, self.guild_id = form, owner, guild_id
        for item in form.children:
            self.add_item(item)

    async def search_access(self, interaction):
        if interaction.user.id != self.owner or interaction.guild_id != self.guild_id:
            raise UserError("Открой собственную форму.")
        await self.form.search_access(interaction)

    async def on_submit(self, interaction):
        await self.search_access(interaction)
        await self.form.on_submit(interaction)

    async def on_error(self, interaction, error):
        await self.form.on_error(interaction, error)


class ModalSearch(discord.ui.View):
    def __init__(self, form, select, owner, guild_id, *, more=False):
        super().__init__(timeout=300)
        self.form, self.select, self.owner, self.guild_id = form, select, owner, guild_id
        self.prompt = (
            "Открой форму, чтобы увидеть следующие варианты."
            if more
            else "Введи запрос для этого списка и продолжи заполнение формы."
        )
        self.resume.disabled = not more

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner or interaction.guild_id != self.guild_id:
            raise UserError("Открой собственную форму.")
        await self.form.search_access(interaction)
        return True

    @discord.ui.button(label="Ввести запрос", emoji="🔎")
    async def query(self, interaction, button):
        async def apply(submit, query):
            if self.is_finished():
                raise UserError("Форма уже открыта.")
            await self.interaction_check(submit)
            previous = self.select.query
            self.select.query = query
            if not self.select.matches():
                self.select.query = previous
                await submit.response.send_message("Совпадений нет.", ephemeral=True)
                return
            self.select.page = 0
            self.resume.disabled = False
            await submit.response.edit_message(
                content="Варианты найдены. Продолжи заполнение.", view=self
            )

        await interaction.response.send_modal(OptionQuery(apply))

    @discord.ui.button(label="Продолжить заполнение", style=discord.ButtonStyle.primary)
    async def resume(self, interaction, button):
        if self.is_finished() or self.resume.disabled:
            raise UserError("Сначала введи запрос.")
        self.stop()
        await interaction.response.send_modal(ResumedForm(self.form, self.owner, self.guild_id))

    async def on_error(self, interaction, error, item):
        from .ui import error_reply

        await error_reply(interaction, error)
