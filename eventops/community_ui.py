import json
import re
import time

import discord

from .access import organizer
from .attendance import ATTENDANCE_LABELS, reputation_text
from .bot_feedback import DM_HINT, dm_text, interaction_text
from .community import (
    NO_PINGS,
    REVIEW_COMMENT_LIMIT,
    feedback_embed,
    review_questions,
    review_scores,
    staff,
    validate_review,
)
from .domain import UserError
from .profiles import CHARACTER_STATUSES, CONTRIBUTIONS, DEAD_WARNING
from .select_search import SearchableModal, SearchableSelect
from .ui import (
    add_back_button,
    clear_dm_actions,
    consume_confirmation,
    error_reply,
    escaped,
    selected_people,
)

PAGE = 25
COLOR = 0xA878FF


async def require_staff(bot, interaction):
    guild = bot.get_guild(bot.config.guild_id)
    if not guild or guild.unavailable or interaction.guild_id not in (guild.id, None):
        raise UserError("Эта команда доступна на настроенном сервере Julian.")
    if interaction.guild_id is not None:
        if organizer(bot, interaction):
            return interaction.user
        raise UserError("Нужна роль организатора.")
    try:
        member = await guild.fetch_member(interaction.user.id)
    except discord.HTTPException:
        member = None
    if not member or member.bot or not staff(guild, member, bot.config.organizer_role_id):
        raise UserError("Нужна роль организатора.")
    return member


class CommunityView(discord.ui.View):
    def __init__(self, bot, user_id, *, organizer=False, allow_dm=False):
        super().__init__(timeout=600)
        self.bot, self.user_id = bot, user_id
        self.organizer, self.allow_dm = organizer, allow_dm
        self.page = 0

    async def check(self, interaction):
        if interaction.user.id != self.user_id:
            raise UserError("Эта панель открыта для другого участника.")
        if interaction.guild_id != self.bot.config.guild_id and not (
            self.allow_dm and interaction.guild_id is None
        ):
            raise UserError("Открой панель на сервере Julian.")
        if self.organizer:
            await require_staff(self.bot, interaction)

    async def interaction_check(self, interaction):
        try:
            await self.check(interaction)
        except UserError as exc:
            await error_reply(interaction, exc)
            return False
        return True

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)

    def pager(self, length, *, row=4):
        end = max(0, (length - 1) // PAGE)
        for label, step in (("‹", -1), ("›", 1)):
            target = self.page + step
            control = discord.ui.Button(label=label, disabled=not 0 <= target <= end, row=row)

            async def flip(interaction, destination=target):
                await interaction.response.defer()
                self.page = destination
                await self.redraw(interaction)

            control.callback = flip
            self.add_item(control)

    async def redraw(self, interaction):
        await interaction.edit_original_response(embed=await self.render(), view=self)

    async def open(self, interaction):
        await interaction.followup.send(
            content=interaction_text(interaction),
            embed=await self.render(),
            view=self,
            ephemeral=True,
        )


class Form(SearchableModal):
    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class AttendanceView(CommunityView):
    def __init__(self, bot, actor, event, candidates, *, dm=False, return_to=None):
        super().__init__(bot, actor, organizer=True, allow_dm=dm)
        self.event, self.candidates = event, sorted(candidates)
        self.return_to = return_to
        self.absent, self.additional, self.excused = set(), set(), set()

    async def render(self):
        self.clear_items()
        names = self.candidates[self.page * PAGE : (self.page + 1) * PAGE]
        guild = self.bot.get_guild(self.bot.config.guild_id)
        embed = discord.Embed(
            title=f"Явка · #{self.event['id']} {self.event['title']}"
            if self.event
            else "🧪 Тест явки и отзывов",
            description=(
                "Отметь отсутствующих во всех страницах списка. Остальные записавшиеся "
                "будут отмечены как пришедшие.\n"
                f"Записались {len(self.candidates)} · не пришли {len(self.absent)} · "
                f"уважительные причины {len(self.excused)} · доп. явка {len(self.additional)}"
            ),
            color=COLOR,
        )
        if not self.candidates:
            embed.description += "\nСохранённый список записи пуст."
        if self.event and self.event.get("unconfirmed_finish"):
            embed.description += (
                "\nDiscord не подтвердил итог. Сверь явку, если событие состоялось."
            )
        if names:
            options = []
            for user_id in names:
                member = guild.get_member(user_id)
                label = member.display_name if member else str(user_id)
                options.append(
                    discord.SelectOption(
                        label=label[:100], value=str(user_id), default=user_id in self.absent
                    )
                )
            select = SearchableSelect(
                placeholder="Кто не пришёл на этой странице?",
                min_values=0,
                max_values=len(names),
                options=options,
                row=0,
            )

            async def pick(interaction):
                await interaction.response.defer()
                self.absent.difference_update(names)
                selected = set(map(int, select.values))
                self.absent.update(selected)
                self.excused.difference_update(selected)
                await self.redraw(interaction)

            select.callback = pick
            self.add_item(select)
            excused = SearchableSelect(
                placeholder="Уважительные причины на этой странице",
                min_values=0,
                max_values=len(names),
                row=3,
                options=[
                    discord.SelectOption(
                        label=o.label, value=o.value, default=int(o.value) in self.excused
                    )
                    for o in options
                ],
            )

            async def pick_excused(interaction):
                await interaction.response.defer()
                self.excused.difference_update(names)
                selected = set(map(int, excused.values))
                self.excused.update(selected)
                self.absent.difference_update(selected)
                await self.redraw(interaction)

            excused.callback = pick_excused
            self.add_item(excused)
            if len(self.candidates) > PAGE:
                self.pager(len(self.candidates))
        if self.event is None:
            return self.debug_controls(embed)
        if not self.allow_dm:
            extras = discord.ui.UserSelect(
                placeholder="Добавить фактически пришедших вне записи",
                min_values=0,
                max_values=25,
                row=1,
                default_values=[
                    discord.SelectDefaultValue(id=uid, type=discord.SelectDefaultValueType.user)
                    for uid in sorted(self.additional)
                ],
            )

            async def extra(interaction):
                await interaction.response.defer()
                self.additional = set(selected_people(interaction, extras.values)) - set(
                    self.candidates
                )
                await self.redraw(interaction)

            extras.callback = extra
            self.add_item(extras)
        else:
            additional = discord.ui.Button(label="Добавить пришедших по ID", row=1)

            async def extra_dm(interaction):
                await self.check(interaction)
                await interaction.response.send_modal(AttendanceExtra(self))

            additional.callback = extra_dm
            self.add_item(additional)
        if self.return_to:
            add_back_button(self, self.return_to, label="К событию", row=2)
        for label, all_present in (("Все пришли", True), ("Записать отметки", False)):
            control = discord.ui.Button(label=label, style=discord.ButtonStyle.primary, row=2)

            async def confirm(interaction, everyone=all_present):
                await self.check(interaction)
                if not await consume_confirmation(self, interaction):
                    return
                present, absent = await self.bot.roles.complete_with_attendance(
                    self.event["id"],
                    self.user_id,
                    self.candidates,
                    () if everyone else self.absent,
                    self.additional,
                    excused=() if everyone else self.excused,
                )
                if self.return_to:
                    await interaction.edit_original_response(
                        embed=await self.return_to.render(), view=self.return_to
                    )
                    await interaction.followup.send(
                        f"Явка записана. Пришли {present}, не пришли {absent}.", ephemeral=True
                    )
                    return
                await interaction.edit_original_response(
                    content=interaction_text(
                        interaction, f"Явка записана. Пришли {present}, не пришли {absent}."
                    ),
                    embed=None,
                    view=None,
                )

            control.callback = confirm
            self.add_item(control)
        return embed


class DebugAttendance(AttendanceView):
    def __init__(self, bot, actor, request_id):
        super().__init__(bot, actor, None, [actor])
        self.request_id = request_id

    async def check(self, interaction):
        from .access import require_setup

        require_setup(self.bot, interaction)
        if interaction.user.id != self.user_id:
            raise UserError("Открой свой тест явки.")

    def debug_controls(self, embed):
        from .ui import default_users

        embed.description = (
            "Все выбранные получат тестовое ЛС. Отметь отсутствующих и уважительные причины. "
            "Остальным придёт форма отзыва с личным предпросмотром.\n"
            "Событие, статистика, ачивки и репутация не изменятся.\n\n"
            f"Участников {len(self.candidates)} · получат форму "
            f"{len(self.candidates) - len(self.absent) - len(self.excused)}"
        )
        roster = discord.ui.UserSelect(
            placeholder="Кому отправить тестовые ЛС?",
            min_values=1,
            max_values=25,
            row=1,
            default_values=default_users(self.candidates),
        )

        async def change(interaction):
            await self.check(interaction)
            self.candidates = selected_people(interaction, roster.values)
            self.absent.intersection_update(self.candidates)
            self.excused.intersection_update(self.candidates)
            await interaction.response.defer()
            await self.redraw(interaction)

        roster.callback = change
        self.add_item(roster)
        send = discord.ui.Button(
            label=f"Отправить тестовые ЛС · {len(self.candidates)}",
            row=4,
            style=discord.ButtonStyle.primary,
        )

        async def confirm(interaction):
            await self.check(interaction)
            if not await consume_confirmation(self, interaction):
                return
            count = await self.bot.roles.attendance.debug_roll_call(
                self.request_id, self.user_id, self.candidates, self.absent, self.excused
            )
            await interaction.edit_original_response(
                content=f"Тестовые ЛС · {len(self.candidates)} в очереди, с формой · {count}.",
                embed=None,
                view=None,
            )

        send.callback = confirm
        self.add_item(send)
        return embed


class AttendanceExtra(Form, title="Пришедшие вне записи"):
    people = discord.ui.TextInput(
        label="Discord ID через пробел",
        placeholder="Скопируй ID участников из Discord",
        max_length=540,
        required=False,
    )

    def __init__(self, panel):
        super().__init__(timeout=600)
        self.panel = panel
        self.people.default = " ".join(map(str, sorted(panel.additional))) or None

    async def on_submit(self, interaction):
        await self.panel.check(interaction)
        ids = str(self.people).split()
        if len(ids) > 25 or any(
            not v.isascii() or not v.isdecimal() or not 0 < int(v) < 2**63 for v in ids
        ):
            raise UserError("Укажи до 25 действительных Discord ID.")
        await interaction.response.defer()
        guild = self.panel.bot.get_guild(self.panel.bot.config.guild_id)
        picked = set(map(int, ids)) - set(self.panel.candidates)
        for uid in picked:
            try:
                member = await guild.fetch_member(uid)
            except discord.NotFound as exc:
                raise UserError("Один из ID не соответствует участнику сервера.") from exc
            if member.bot:
                raise UserError("В ведомости учитываются участники сервера.")
        self.panel.additional = picked
        await self.panel.redraw(interaction)


async def open_attendance(bot, interaction, event_id):
    await require_staff(bot, interaction)
    event, candidates = await bot.roles.preview_attendance(event_id)
    await AttendanceView(
        bot, interaction.user.id, event, candidates, dm=interaction.guild_id is None
    ).open(interaction)


class BalanceEdit(Form, title="Изменить баланс репутации"):
    def __init__(self, bot, actor, target, request_id, panel=None):
        super().__init__(timeout=600)
        self.bot, self.actor, self.target, self.request_id, self.panel = (
            bot,
            actor,
            target,
            request_id,
            panel,
        )
        self.delta = discord.ui.TextInput(placeholder="Например, +2 или −1", max_length=5)
        self.reason = discord.ui.TextInput(placeholder="За что меняется баланс?", max_length=240)
        self.add_item(
            discord.ui.Label(
                text="Сколько прибавить или вычесть?",
                component=self.delta,
                description="От −9999 до +9999. Неявки и ограничения не изменятся.",
            )
        )
        self.add_item(discord.ui.Label(text="Причина", component=self.reason))

    async def on_submit(self, interaction):
        if interaction.guild_id != self.bot.config.guild_id or interaction.user.id != self.actor:
            raise UserError("Открой свою форму на сервере.")
        await require_staff(self.bot, interaction)
        from .moderation_ui import require_mod

        await require_mod(self.bot, interaction)
        value = str(self.delta).strip().replace("−", "-")
        if not re.fullmatch(r"[+-]?[0-9]{1,4}", value):
            raise UserError("Укажи целое число, например +2 или −1.")
        await interaction.response.defer(ephemeral=True, thinking=self.panel is None)
        if not await self.bot.community.member(interaction.guild, self.target):
            raise UserError("Выбери участника сервера.")
        result = await self.bot.roles.attendance.adjust_balance(
            self.target, self.actor, int(value), str(self.reason), self.request_id
        )
        await interaction.followup.send(
            f"Баланс <@{self.target}> изменён на {int(value):+d}. Теперь {result.score:+d}.",
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )
        if self.panel:
            await self.panel.redraw(interaction)


class ReputationEdit(Form):
    def __init__(self, view, user_id, *, event_id=None):
        super().__init__(title="Исправить явку" if event_id else "Изменить ограничение")
        self.panel, self.user_id, self.event_id = view, user_id, event_id
        self.reason = discord.ui.TextInput(
            label="Причина", max_length=240, placeholder="Почему нужно изменить запись?"
        )
        if event_id:
            self.change = SearchableSelect(
                options=[
                    discord.SelectOption(label=label, value=status)
                    for status, label in ATTENDANCE_LABELS.items()
                ],
            )
            self.add_item(discord.ui.Label(text="Отметка", component=self.change))
        else:
            self.change = discord.ui.TextInput(
                label="Дни ограничения, 0 — снять", max_length=2, placeholder="0–90"
            )
            self.add_item(self.change)
        self.add_item(self.reason)

    async def search_access(self, interaction):
        await self.panel.check(interaction)

    async def on_submit(self, interaction):
        await self.panel.check(interaction)
        await interaction.response.defer()
        attendance = self.panel.bot.roles.attendance
        actor = interaction.user.id
        if self.event_id:
            await attendance.correct(
                self.event_id, self.user_id, actor, self.change.values[0], str(self.reason)
            )
        else:
            from .moderation_ui import require_mod

            await require_mod(self.panel.bot, interaction)
            value = str(self.change).strip()
            if not re.fullmatch(r"[0-9]{1,2}", value):
                raise UserError("Укажи целое число от 0 до 90.")
            await attendance.reset(self.user_id, actor, int(value), str(self.reason))
        self.panel.bot.roles.requested = True
        await self.panel.redraw(interaction)


class ReputationView(CommunityView):
    def __init__(self, bot, actor, user_id=None):
        super().__init__(bot, actor, organizer=True)
        self.selected = user_id

    async def render(self):
        if await self.bot.roles.attendance.refresh_expired(int(time.time())):
            self.bot.roles.requested = True
        self.clear_items()
        guild = self.bot.get_guild(self.bot.config.guild_id)
        rows = await self.bot.db.rows(
            "SELECT * FROM reputation WHERE strikes>0 OR blocked_until IS NOT NULL "
            "ORDER BY blocked_until DESC,strikes DESC,user_id"
        )
        self.page = min(self.page, max(0, (len(rows) - 1) // PAGE))
        visible = rows[self.page * PAGE : (self.page + 1) * PAGE]
        embed = discord.Embed(title="⚖️ Неявки и ограничения", color=COLOR)
        if visible:
            menu = SearchableSelect(
                placeholder="Выбрать участника для правки",
                row=0,
                options=[
                    discord.SelectOption(
                        label=(
                            member.display_name
                            if (member := guild.get_member(row["user_id"]))
                            else str(row["user_id"])
                        )[:100],
                        value=str(row["user_id"]),
                        description=f"Неявки · {row['strikes']}",
                        default=row["user_id"] == self.selected,
                    )
                    for row in visible
                ],
            )

            async def choose(interaction):
                await interaction.response.defer()
                self.selected = int(menu.values[0])
                await self.redraw(interaction)

            menu.callback = choose
            self.add_item(menu)
            self.pager(len(rows))
            embed.description = "\n".join(
                f"<@{row['user_id']}> · {reputation_text(row).replace(chr(10), ' ')}"
                for row in visible
            )
        else:
            embed.description = "Сейчас ни у кого нет непогашенных неявок или ограничения."
        if self.selected is None:
            return embed
        state = await self.bot.roles.attendance.reputation(self.selected)
        embed.add_field(
            name="Выбран участник",
            value=(
                f"<@{self.selected}>\n{reputation_text(state)}"
                + (f"\nПересчёт <t:{state['next_check']}:R>." if state.get("next_check") else "")
            ),
            inline=False,
        )
        external = await self.bot.db.rows(
            "SELECT day,reason,status FROM manual_marks WHERE user_id=? "
            "ORDER BY happened_at DESC,id DESC LIMIT 5",
            (self.selected,),
        )
        if external:
            embed.add_field(
                name="Последние отметки без события",
                value="\n".join(
                    f"{m['day']} · {ATTENDANCE_LABELS[m['status']]} · "
                    + escaped(" ".join(m["reason"].split()))[:140]
                    for m in external
                ),
                inline=False,
            )
        marks = await self.bot.db.rows(
            "SELECT a.event_id,a.status,e.title FROM attendance a "
            "JOIN events e ON e.id=a.event_id WHERE a.user_id=? "
            "ORDER BY a.happened_at DESC,a.event_id DESC LIMIT 25",
            (self.selected,),
        )
        if marks:
            mark = SearchableSelect(
                placeholder="Исправить отметку в событии",
                row=1,
                options=[
                    discord.SelectOption(
                        label=f"#{row['event_id']} · {row['title']}"[:100],
                        value=str(row["event_id"]),
                        description=ATTENDANCE_LABELS[row["status"]],
                    )
                    for row in marks
                ],
            )

            async def correct(interaction):
                await interaction.response.send_modal(
                    ReputationEdit(self, self.selected, event_id=int(mark.values[0]))
                )

            mark.callback = correct
            self.add_item(mark)
        button = discord.ui.Button(label="Снять или назначить ограничение", row=2)

        async def adjust(interaction):
            await interaction.response.send_modal(ReputationEdit(self, self.selected))

        button.callback = adjust
        self.add_item(button)
        balance = discord.ui.Button(label="Изменить баланс", emoji="⚖️", row=2)

        async def adjust_score(interaction):
            await self.check(interaction)
            await interaction.response.send_modal(
                BalanceEdit(self.bot, self.user_id, self.selected, interaction.id, self)
            )

        balance.callback = adjust_score
        self.add_item(balance)
        return embed


def profile_embed(snapshot):
    layout = snapshot.get(
        "layout", ["reputation", "counts", "events", "characters", "achievements", "kudos"]
    )
    labels = snapshot.get("labels", CONTRIBUTIONS)
    embed = discord.Embed(
        title="👤 Профиль участника", description=f"<@{snapshot['user_id']}>", color=0x4DB6AC
    )
    for section in layout:
        if section == "reputation":
            embed.add_field(
                name="Репутация", value=reputation_text(snapshot["reputation"]), inline=False
            )
            if snapshot.get("public_violations"):
                embed.add_field(
                    name="Публичные нарушения",
                    value=snapshot["public_violations"][:960],
                    inline=False,
                )
        elif section == "counts":
            stats = [
                f"{escaped(labels.get(key, key))} · {value}"
                for key, value in snapshot["counts"].items()
                if value
            ]
            if stats:
                embed.add_field(
                    name="Участие в событиях", value="\n".join(stats)[:1000], inline=False
                )
        elif snapshot[section]:
            title = {
                "events": "🗓 События",
                "characters": "🎭 Персонажи",
                "achievements": "🏆 Ачивки",
                "kudos": "⭐ Звёзды",
            }[section]
            embed.add_field(name=title, value=f"Записей · {len(snapshot[section])}", inline=False)
    if not layout:
        embed.add_field(
            name="Пустой профиль", value="Выбери разделы через /профиль конструктор.", inline=False
        )
    return embed


class TotemPicker(CommunityView):
    def __init__(self, card):
        super().__init__(card.bot, card.user_id, allow_dm=card.allow_dm)
        self.card = card

    async def check(self, interaction):
        await self.card.check(interaction)
        if self.card.snapshot["user_id"] != interaction.user.id:
            raise UserError("Открой свой профиль.")

    async def render(self):
        self.clear_items()
        guild = self.bot.get_guild(self.bot.config.guild_id)
        icons = sorted((e for e in guild.emojis if e.available), key=lambda e: e.name.casefold())
        self.page = min(self.page, max(0, (len(icons) - 1) // PAGE))
        if icons:
            choices = [
                discord.SelectOption(label=e.name, value=str(e.id), emoji=str(e)) for e in icons
            ]
            menu = SearchableSelect(
                placeholder="Тотем нового персонажа",
                row=0,
                options=choices[self.page * PAGE : (self.page + 1) * PAGE],
                search_options=choices,
            )

            async def pick(interaction):
                await self.check(interaction)
                selected = next(
                    (e for e in guild.emojis if str(e.id) == menu.values[0] and e.available), None
                )
                if not selected:
                    raise UserError("Эмодзи недоступен. Открой список заново.")
                form = CharacterEditor(self.card, None)
                form.emoji_input.default = str(selected)
                await interaction.response.send_modal(form)

            menu.callback = pick
            self.add_item(menu)
        if len(icons) > PAGE:
            self.pager(len(icons), row=1)
        add_back_button(self, self.card, label="К персонажам", row=2)
        return discord.Embed(
            title="Тотем · эмодзи сервера",
            color=COLOR,
            description="Выбери эмодзи, чтобы открыть создание персонажа."
            if icons
            else "Нет доступных эмодзи сервера.",
        )


class CharacterEditor(Form, title="Персонаж"):
    def __init__(self, card, previous):
        super().__init__()
        self.card, self.previous = card, previous
        for key, label, limit, example in (
            ("name", "Имя", 50, "Имя персонажа"),
            ("emoji", "Тотем", 256, "🦊, :имя_эмодзи: или ссылка на эмодзи Discord"),
            ("story", "Биография", 350, "Что рассказать о персонаже?"),
            ("quote", "Цитата", 240, "Фраза персонажа после события"),
        ):
            field = discord.ui.TextInput(
                default=(previous or {}).get(key),
                max_length=limit,
                required=key in ("name", "emoji"),
                placeholder=example,
            )
            setattr(self, key + "_input", field)
            self.add_item(discord.ui.Label(text=label, component=field))
        self.status = SearchableSelect(
            options=[
                discord.SelectOption(
                    label=label, value=key, default=key == (previous or {}).get("status", "alive")
                )
                for key, label in CHARACTER_STATUSES.items()
            ]
        )
        self.add_item(
            discord.ui.Label(text="Статус", description=DEAD_WARNING, component=self.status)
        )

    async def search_access(self, interaction):
        await self.card.check(interaction)

    async def on_submit(self, interaction):
        from .access import require_home
        from .profiles import checked_emoji

        card = self.card
        if card.feedback_event is None:
            require_home(card.bot, interaction)
        await card.check(interaction)
        if card.snapshot["user_id"] != interaction.user.id:
            raise UserError("Открой свой профиль.")
        await interaction.response.defer()
        emoji = await checked_emoji(
            str(self.emoji_input),
            interaction.guild or card.bot.get_guild(card.bot.config.guild_id),
            card.bot,
        )
        await card.bot.community.profiles.character(
            card.user_id,
            str(self.name_input),
            emoji,
            str(self.story_input),
            edit=self.previous["name"] if self.previous else None,
            previous=(self.previous["id"], self.previous["revision"]) if self.previous else None,
            quote=str(self.quote_input),
            status=self.status.values[0],
        )
        card.snapshot = await card.bot.community.profiles.snapshot(card.user_id)
        if card.feedback_event is not None:
            card.snapshot["layout"] = ["characters"]
        card.selected = None
        await card.redraw(interaction)


class ProfileView(CommunityView):
    TABS = {
        "events": "События",
        "characters": "Персонажи",
        "achievements": "Ачивки",
        "kudos": "Звёзды",
    }

    def __init__(
        self, bot, viewer, snapshot, *, allow_dm=False, return_to=None, feedback_event=None
    ):
        super().__init__(bot, viewer, allow_dm=allow_dm)
        self.snapshot, self.tab, self.selected = snapshot, "events", None
        self.return_to = return_to
        self.feedback_event = feedback_event

    async def check(self, interaction):
        await super().check(interaction)
        if self.feedback_event is not None:
            await check_feedback_character(self.bot, interaction, self.feedback_event)

    async def render(self):
        self.clear_items()
        if self.return_to is not None:
            add_back_button(self, self.return_to, label="В кабинет", row=3)
        embed = profile_embed(self.snapshot)
        if (
            self.snapshot["user_id"] == self.user_id
            and not self.allow_dm
            and "all_groups" in self.snapshot
        ):
            from .dashboard import follow
            from .faction_ui import FactionsPanel

            follow(self, "Мои фракции", "🏳️", 3, lambda: FactionsPanel(self.bot, self.user_id))
        layout = self.snapshot.get("layout", list(self.TABS))
        sections = [tab for tab in layout if tab in self.TABS]
        if self.tab not in sections:
            self.tab = sections[0] if sections else None
        for tab in sections:
            label = self.TABS[tab]
            button = discord.ui.Button(
                label=label,
                emoji={"events": "🗓", "characters": "🎭", "achievements": "🏆", "kudos": "⭐"}[tab],
                row=0,
                disabled=tab == self.tab,
                style=discord.ButtonStyle.primary
                if tab == self.tab
                else discord.ButtonStyle.secondary,
            )

            async def switch(interaction, target=tab):
                await interaction.response.defer()
                self.tab, self.page, self.selected = target, 0, None
                await self.redraw(interaction)

            button.callback = switch
            self.add_item(button)
        if not self.tab:
            return embed
        records = self.snapshot[self.tab]
        if (
            self.tab == "characters"
            and self.snapshot["user_id"] == self.user_id
            and (
                (not self.allow_dm and "all_groups" in self.snapshot)
                or self.feedback_event is not None
            )
        ):

            def editor(label, previous):
                button = discord.ui.Button(label=label, emoji="✏️", row=2)

                async def open_editor(interaction):
                    await self.check(interaction)
                    await interaction.response.send_modal(CharacterEditor(self, previous))

                button.callback = open_editor
                self.add_item(button)

            editor("Создать персонажа", None)
            guild = self.bot.get_guild(self.bot.config.guild_id)
            if guild and any(e.available for e in getattr(guild, "emojis", ())):
                from .ui import replace_view

                pick = discord.ui.Button(label="Создать с эмодзи сервера", emoji="😀", row=2)

                async def pick_totem(interaction):
                    await self.check(interaction)
                    await replace_view(interaction, TotemPicker(self))

                pick.callback = pick_totem
                self.add_item(pick)
            if self.selected is not None and records[self.selected].get("status") != "dead":
                editor("Редактировать", records[self.selected])
        if not records:
            embed.set_footer(text=f"{self.TABS[self.tab]} · пока пусто")
            return embed
        offset = self.page * PAGE

        def label(item):
            if self.tab == "events":
                return f"#{item['id']} {item['title']}"
            if self.tab == "kudos":
                return f"⭐ {item['message']}"
            return f"#{item['id']} {item['name']}" if "id" in item else item["name"]

        menu = SearchableSelect(
            placeholder=f"{self.TABS[self.tab]} · выбрать запись",
            row=1,
            options=[
                discord.SelectOption(
                    label=label(item)[:100],
                    value=str(offset + local),
                    default=offset + local == self.selected,
                )
                for local, item in enumerate(records[offset : offset + PAGE])
            ],
        )

        async def choose(interaction):
            await interaction.response.defer()
            self.selected = int(menu.values[0])
            await self.redraw(interaction)

        menu.callback = choose
        self.add_item(menu)
        self.pager(len(records))
        if self.selected is not None:
            data = records[self.selected]
            if self.tab == "events":
                labels = self.snapshot.get("labels", CONTRIBUTIONS)
                value = ", ".join(escaped(labels.get(role, role)) for role in data["roles"])
                if data["starts"]:
                    value += f" · <t:{data['starts']}:D>"
            elif self.tab == "characters":
                status = CHARACTER_STATUSES[data.get("status", "alive")]
                value = f"{data['emoji']} {status}"
                if data["story"]:
                    value += "\n" + escaped(data["story"])
                if data.get("quote"):
                    value += "\n«" + escaped(data["quote"]) + "»"
            elif self.tab == "achievements":
                source = "За участие в событии" if data["id"] < 0 else "Получено"
                value = f"{data['emoji']} {source} · <t:{data['granted_at']}:D>"
            else:
                value = f"От <@{data['author_id']}> · {data['day']}\n{escaped(data['message'])}"
            embed.add_field(name=escaped(label(data))[:256], value=value[:1024], inline=False)
        return embed


async def debug_invite(bot, request_id, uid):
    row = await bot.db.one(
        "SELECT data FROM jobs WHERE kind='debug_attendance' AND subject_id=? AND user_id=?",
        (request_id, uid),
    )
    data = json.loads(row["data"]) if row else {}
    if data.get("mark") != "present" or data["expires"] <= time.time():
        raise UserError("Тестовая форма закрыта или предназначена другому участнику.")
    return data


class ContinueFeedback(CommunityView):
    def __init__(self, form, scores):
        super().__init__(form.bot, form.user_id, allow_dm=True)
        self.form, self.scores = form, scores

    @discord.ui.button(label="К комментарию", emoji="💬", style=discord.ButtonStyle.primary)
    async def finish(self, interaction, button):
        await self.check(interaction)
        await interaction.response.send_modal(
            FeedbackForm(
                self.bot,
                self.form.event_id,
                self.user_id,
                criteria=self.form.criteria,
                entry=self.form.entry,
                config=self.form.config,
                scores=self.scores,
                debug_id=self.form.debug_id,
            )
        )


class FeedbackForm(Form, title="Впечатления о событии"):
    def __init__(
        self,
        bot,
        event_id,
        user_id,
        *,
        criteria,
        entry=None,
        config=None,
        scores=None,
        debug_id=None,
    ):
        super().__init__(timeout=600)
        self.bot, self.event_id, self.user_id = bot, event_id, user_id
        self.debug_id = debug_id
        self.criteria, self.entry, self.config, self.scores = criteria, entry, config or {}, scores
        self.rating_inputs = []
        saved = review_scores(entry["ratings"]) if entry else {}
        if scores is None:
            for label in criteria:
                select = SearchableSelect(
                    placeholder="Выберите оценку от 1 до 5",
                    options=[
                        discord.SelectOption(
                            label=str(n), value=str(n), default=saved.get(label) == n
                        )
                        for n in range(1, 6)
                    ],
                )
                self.rating_inputs.append(select)
                self.add_item(discord.ui.Label(text=label, component=select))
        self.more = scores is None and len(criteria) > 3
        if self.more:
            self.title = "Оценки · шаг 1 из 2"
            return
        if scores is not None:
            self.title = "Комментарий · шаг 2 из 2"
        anonymous = bool(entry["anonymous"]) if entry else self.config.get("anonymous", True)
        self.identity = SearchableSelect(
            options=[
                discord.SelectOption(
                    label="Скрыть имя в обсуждении", value="yes", default=bool(anonymous)
                ),
                discord.SelectOption(label="Показать моё имя", value="no", default=not anonymous),
            ]
        )
        self.add_item(
            discord.ui.Label(
                text="Имя автора",
                component=self.identity,
                description="Выберите, как подписать ответ в обсуждении события.",
            )
        )
        self.comment = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            max_length=REVIEW_COMMENT_LIMIT,
            required=bool(self.config.get("comment_required")) or not criteria,
            default=entry["comment"] if entry else None,
            placeholder="Что понравилось? Что стоит изменить?",
        )
        self.add_item(discord.ui.Label(text="Комментарий", component=self.comment))

    async def search_access(self, interaction):
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if interaction.guild_id is not None or interaction.user.id != self.user_id or not guild:
            raise UserError("Открой форму из своих личных сообщений.")
        if self.debug_id is not None:
            await debug_invite(self.bot, self.debug_id, self.user_id)

    async def on_submit(self, interaction):
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if interaction.guild_id is not None or interaction.user.id != self.user_id or not guild:
            raise UserError("Открой форму из своих личных сообщений.")
        if self.debug_id is not None:
            await debug_invite(self.bot, self.debug_id, self.user_id)
        if self.more:
            scores = [int(field.values[0]) for field in self.rating_inputs]
            await interaction.response.send_message(
                dm_text("Оценки выбраны. На следующем шаге укажите видимость имени и комментарий."),
                view=ContinueFeedback(self, scores),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await self.bot.community.member(guild, self.user_id):
            raise UserError("Форма доступна участникам сервера.")
        scores = (
            self.scores
            if self.scores is not None
            else [int(f.values[0]) for f in self.rating_inputs]
        )
        if self.debug_id is not None:
            comment = validate_review(
                self.criteria, scores, str(self.comment), self.config.get("comment_required")
            )
            entry = {
                "user_id": self.user_id,
                "anonymous": self.identity.values[0] == "yes",
                "ratings": json.dumps(dict(zip(self.criteria, scores, strict=True))),
                "comment": comment,
            }
            await interaction.followup.send(
                dm_text("🧪 Так выглядел бы отзыв. Он не сохранён и не опубликован."),
                embed=feedback_embed("", entry, internal=False),
                allowed_mentions=NO_PINGS,
                ephemeral=True,
            )
            return
        await self.bot.community.feedback(
            self.event_id,
            self.user_id,
            self.identity.values[0] == "yes",
            scores,
            str(self.comment),
            revision=self.entry["revision"] if self.entry else None,
        )
        await interaction.followup.send(
            dm_text(
                "Ответ сохранён. Хотите добавить персонажа или обновить его цитату и статус? "
                + DEAD_WARNING
            ),
            view=entry_view(self.event_id, ("feedback_character", "🎭 Персонажи")),
            ephemeral=True,
        )


async def check_feedback_character(bot, interaction, event_id):
    guild = bot.get_guild(bot.config.guild_id)
    uid = interaction.user.id
    if interaction.guild_id is not None or not guild or not await bot.community.member(guild, uid):
        raise UserError("Открой сообщение об отзыве в своих ЛС с Julian.")
    if not await bot.db.one(
        "SELECT 1 FROM feedback f JOIN attendance a USING(event_id,user_id) "
        "WHERE f.event_id=? AND f.user_id=? AND a.status='present'",
        (event_id, uid),
    ):
        raise UserError("Эта кнопка доступна после отправки своего отзыва.")


async def card_snapshot(community, card_id):
    row = await community.db.one("SELECT snapshot FROM public_cards WHERE id=?", (card_id,))
    if not row:
        raise UserError("Эта карточка уже недоступна.")
    snapshot = json.loads(row["snapshot"])
    from .moderation import public_history

    snapshot["reputation"] = await community.attendance.reputation(snapshot["user_id"])
    snapshot["public_violations"] = (await public_history(community.db, snapshot["user_id"]))[:960]
    return snapshot


async def share_profile(community, channel, card_id, *, requester=None):
    snapshot = await card_snapshot(community, card_id)
    if isinstance(channel, (discord.TextChannel, discord.Thread)):
        await community.db.write(
            "UPDATE public_cards SET channel_id=? WHERE id=?", (channel.id, card_id)
        )
    await channel.send(
        content=(
            f"<@{requester}>, профиль разрешили показать."
            if requester
            else DM_HINT
            if isinstance(channel, (discord.Member, discord.User, discord.DMChannel))
            else None
        ),
        embed=profile_embed(snapshot),
        view=entry_view(card_id, ("public_card", "Открыть профиль")),
        allowed_mentions=(
            discord.AllowedMentions(everyone=False, roles=False, users=[discord.Object(requester)])
            if requester
            else NO_PINGS
        ),
    )


class CommunityButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"julian:community:(?P<action>\w+):(?P<subject>\d+)",
):
    def __init__(self, item, action, subject):
        super().__init__(item)
        self.action, self.subject = action, subject

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(item, match["action"], int(match["subject"]))

    async def callback(self, interaction):
        try:
            await self.open_entry(interaction)
        except Exception as exc:
            await error_reply(interaction, exc)

    async def open_entry(self, interaction):
        bot = interaction.client
        if self.action == "public_card":
            dm = interaction.guild_id is None
            if dm:
                recipient = await bot.db.one(
                    "SELECT 1 FROM profile_shares WHERE card_id=? AND kind='dm' AND target=?",
                    (self.subject, interaction.user.id),
                )
                guild = bot.get_guild(bot.config.guild_id)
                if (
                    not recipient
                    or not guild
                    or not await bot.community.member(guild, interaction.user.id)
                ):
                    raise UserError("Профиль недоступен.")
            elif interaction.guild_id != bot.config.guild_id or not await bot.db.one(
                "SELECT 1 FROM public_cards WHERE id=? AND channel_id=?",
                (self.subject, interaction.channel_id or 0),
            ):
                raise UserError("Открой карточку в исходном канале.")
            await interaction.response.defer(ephemeral=True, thinking=True)
            snapshot = await card_snapshot(bot.community, self.subject)
            await ProfileView(bot, interaction.user.id, snapshot, allow_dm=dm).open(interaction)
            return
        if interaction.guild_id is not None:
            raise UserError("Открой это сообщение в ЛС с Julian.")
        if self.action in ("mute_event", "unmute_event", "mute_reminders", "unmute_reminders"):
            native = self.action.endswith("_event")
            mute = self.action.startswith("mute_")
            uid = interaction.user.id
            async with bot.db.transaction() as conn:
                if mute and native:
                    await conn.execute(
                        "INSERT OR IGNORE INTO muted_event_reminders SELECT event_id,user_id "
                        "FROM interests WHERE event_id=? AND user_id=?",
                        (self.subject, uid),
                    )
                elif mute:
                    await conn.execute(
                        "INSERT OR IGNORE INTO muted_planner_reminders "
                        "SELECT id,? FROM events WHERE id=?",
                        (uid, self.subject),
                    )
                else:
                    # Subscription and reminder buttons use different IDs for the same event.
                    planner_id = "(SELECT id FROM events WHERE discord_id=?)" if native else "?"
                    native_id = "?" if native else "(SELECT discord_id FROM events WHERE id=?)"
                    await conn.execute(
                        "DELETE FROM muted_planner_reminders "
                        f"WHERE event_id={planner_id} AND user_id=?",
                        (self.subject, uid),
                    )
                    await conn.execute(
                        "DELETE FROM muted_event_reminders "
                        f"WHERE native_id={native_id} AND user_id=?",
                        (self.subject, uid),
                    )
            action = ("unmute_" if mute else "mute_") + ("event" if native else "reminders")
            label = "Включить напоминания" if mute else "Отключить напоминания"
            await interaction.response.edit_message(view=entry_view(self.subject, (action, label)))
            return
        if self.action == "attendance":
            await interaction.response.defer(ephemeral=True, thinking=True)
            await open_attendance(bot, interaction, self.subject)
            return
        if self.action == "feedback_character":
            await interaction.response.defer(ephemeral=True, thinking=True)
            await check_feedback_character(bot, interaction, self.subject)
            snapshot = await bot.community.profiles.snapshot(interaction.user.id)
            snapshot["layout"] = ["characters"]
            await ProfileView(
                bot, interaction.user.id, snapshot, allow_dm=True, feedback_event=self.subject
            ).open(interaction)
            return
        guild = bot.get_guild(bot.config.guild_id)
        member = await bot.community.member(guild, interaction.user.id) if guild else None
        if not member:
            raise UserError("Это действие доступно участникам сервера.")
        if self.action == "debug_feedback":
            data = await debug_invite(bot, self.subject, member.id)
            await interaction.response.send_modal(
                FeedbackForm(
                    bot,
                    None,
                    member.id,
                    criteria=json.loads(data["criteria"]),
                    config=data["config"],
                    debug_id=self.subject,
                )
            )
            return
        if self.action == "feedback":
            permitted = await bot.db.one(
                "SELECT 1 FROM attendance a JOIN event_closures c ON c.event_id=a.event_id "
                "JOIN instance i ON i.id=1 WHERE a.event_id=? AND a.user_id=? "
                "AND a.status='present' AND c.feedback_thread IS NOT NULL "
                "AND c.closed_at+i.feedback_days*86400>unixepoch()",
                (self.subject, member.id),
            )
            if not permitted:
                raise UserError("Форма закрыта или недоступна этому участнику.")
            entry = await bot.db.one(
                "SELECT * FROM feedback WHERE event_id=? AND user_id=?", (self.subject, member.id)
            )
            config = await bot.db.one(
                "SELECT * FROM feedback_config WHERE event_id=?", (self.subject,)
            )
            await interaction.response.send_modal(
                FeedbackForm(
                    bot,
                    self.subject,
                    member.id,
                    criteria=await review_questions(bot.db, self.subject),
                    entry=entry,
                    config=config,
                )
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if self.action not in ("profile_yes", "profile_no", "profile_preview"):
            raise UserError("Кнопка устарела.")
        row = await bot.db.one(
            "SELECT * FROM requests WHERE id=? AND owner=? AND state='pending' AND expires>?",
            (self.subject, member.id, int(time.time())),
        )
        if not row:
            raise UserError("Этот запрос уже закрыт или устарел.")
        if self.action == "profile_preview":
            snapshot = await bot.community.profiles.snapshot(member.id)
            await ProfileView(bot, member.id, snapshot, allow_dm=True).open(interaction)
            return
        consent = self.action == "profile_yes"
        snapshot = await bot.community.profiles.snapshot(member.id) if consent else None
        await bot.community.profiles.answer(
            self.subject, member.id, consent=consent, snapshot=snapshot
        )
        await clear_dm_actions(interaction)
        text = "Профиль отправится в канал запроса." if consent else "Запрос отклонён."
        await interaction.followup.send(dm_text(text), ephemeral=True)


def entry_view(subject, *actions):
    view = discord.ui.View(timeout=None)
    for action, label in actions:
        item = discord.ui.Button(
            label=label,
            custom_id=f"julian:community:{action}:{subject}",
            style=discord.ButtonStyle.primary
            if action not in ("profile_no", "profile_preview")
            else discord.ButtonStyle.secondary,
        )
        view.add_item(CommunityButton(item, action, subject))
    return view
