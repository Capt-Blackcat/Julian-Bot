import json
import re
import time

import discord

from .attendance import ATTENDANCE_LABELS, reputation_text
from .community import NO_PINGS, REVIEW_COMMENT_LIMIT, staff
from .domain import UserError
from .profiles import CONTRIBUTIONS
from .ui import error_reply, escaped, selected_people

PAGE = 25
COLOR = 0xA878FF


async def require_staff(bot, interaction):
    guild = bot.get_guild(bot.config.guild_id)
    if not guild or interaction.guild_id not in (guild.id, None):
        raise UserError("Эта команда доступна на настроенном сервере Julian.")
    member = await bot.community.member(guild, interaction.user.id)
    if not member or not staff(guild, member, bot.config.organizer_role_id):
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
            raise UserError("Эта плашка открыта для другого участника.")
        if interaction.guild_id != self.bot.config.guild_id and not (
            self.allow_dm and interaction.guild_id is None
        ):
            raise UserError("Открой плашку на сервере Julian.")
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
        await interaction.followup.send(embed=await self.render(), view=self, ephemeral=True)


class Form(discord.ui.Modal):
    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class AttendanceView(CommunityView):
    def __init__(self, bot, actor, event, candidates, *, dm=False):
        super().__init__(bot, actor, organizer=True, allow_dm=dm)
        self.event, self.candidates = event, sorted(candidates)
        self.absent, self.additional = set(), set()

    async def render(self):
        self.clear_items()
        names = self.candidates[self.page * PAGE : (self.page + 1) * PAGE]
        guild = self.bot.get_guild(self.bot.config.guild_id)
        embed = discord.Embed(
            title=f"Явка · #{self.event['id']} {self.event['title']}",
            description=(
                "Отметь отсутствующих во всех страницах списка. Остальные записавшиеся "
                "будут отмечены как пришедшие.\n"
                f"Записались {len(self.candidates)} · не пришли {len(self.absent)} · "
                f"доп. явка {len(self.additional)}"
            ),
            color=COLOR,
        )
        if not self.candidates:
            embed.description += "\nСохранённый список записи пуст."
        if self.event.get("unconfirmed_finish"):
            embed.description += "\nDiscord не подтвердил итог. Сверь явку, если ивент состоялся."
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
            select = discord.ui.Select(
                placeholder="Кто не пришёл на этой странице?",
                min_values=0,
                max_values=len(names),
                options=options,
                row=0,
            )

            async def pick(interaction):
                await interaction.response.defer()
                self.absent.difference_update(names)
                self.absent.update(map(int, select.values))
                await self.redraw(interaction)

            select.callback = pick
            self.add_item(select)
            self.pager(len(self.candidates))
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
        for label, all_present in (("Все пришли", True), ("Записать отметки", False)):
            control = discord.ui.Button(label=label, style=discord.ButtonStyle.primary, row=2)

            async def confirm(interaction, everyone=all_present):
                await interaction.response.defer()
                await self.check(interaction)
                present, absent = await self.bot.roles.complete_with_attendance(
                    self.event["id"],
                    self.user_id,
                    self.candidates,
                    () if everyone else self.absent,
                    self.additional,
                )
                await interaction.edit_original_response(
                    content=f"Явка записана. Пришли {present}, не пришли {absent}.",
                    embed=None,
                    view=None,
                )
                self.stop()

            control.callback = confirm
            self.add_item(control)
        return embed


async def open_attendance(bot, interaction, event_id):
    await require_staff(bot, interaction)
    event, candidates = await bot.roles.preview_attendance(event_id)
    await AttendanceView(
        bot, interaction.user.id, event, candidates, dm=interaction.guild_id is None
    ).open(interaction)


class ReputationEdit(Form):
    def __init__(self, view, user_id, *, event_id=None):
        super().__init__(title="Исправить явку" if event_id else "Изменить ограничение")
        self.panel, self.user_id, self.event_id = view, user_id, event_id
        self.reason = discord.ui.TextInput(label="Причина", max_length=240)
        if event_id:
            self.change = discord.ui.Select(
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
            "SELECT * FROM profiles.reputation WHERE strikes>0 OR blocked_until IS NOT NULL "
            "ORDER BY blocked_until DESC,strikes DESC,user_id"
        )
        self.page = min(self.page, max(0, (len(rows) - 1) // PAGE))
        visible = rows[self.page * PAGE : (self.page + 1) * PAGE]
        embed = discord.Embed(title="Список плохих детей", color=COLOR)
        if visible:
            menu = discord.ui.Select(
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
        marks = await self.bot.db.rows(
            "SELECT a.event_id,a.status,e.title FROM profiles.attendance a "
            "JOIN events e ON e.id=a.event_id WHERE a.user_id=? "
            "ORDER BY a.happened_at DESC,a.event_id DESC LIMIT 25",
            (self.selected,),
        )
        if marks:
            mark = discord.ui.Select(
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
        return embed


def profile_embed(snapshot):
    counts = snapshot["counts"]
    stats = (
        "\n".join(f"{CONTRIBUTIONS[key]} · {value}" for key, value in counts.items() if value)
        or "Пока пусто."
    )
    embed = discord.Embed(
        title="Анкета участника",
        description=f"<@{snapshot['user_id']}>\n{reputation_text(snapshot['reputation'])}",
        color=COLOR,
    )
    embed.add_field(name="Участие в ивентах", value=stats, inline=False)
    embed.add_field(
        name="В анкете",
        value=(
            f"Событий {len(snapshot['events'])} · персонажей {len(snapshot['characters'])} · "
            f"ачивок {len(snapshot['achievements'])} · звёзд {len(snapshot['kudos'])}"
        ),
        inline=False,
    )
    return embed


class ProfileView(CommunityView):
    TABS = {
        "events": "События",
        "characters": "Персонажи",
        "achievements": "Ачивки",
        "kudos": "Звёзды",
    }

    def __init__(self, bot, viewer, snapshot, *, allow_dm=False):
        super().__init__(bot, viewer, allow_dm=allow_dm)
        self.snapshot, self.tab, self.selected = snapshot, "events", None

    async def render(self):
        self.clear_items()
        embed = profile_embed(self.snapshot)
        for tab, label in self.TABS.items():
            button = discord.ui.Button(
                label=label,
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
        records = self.snapshot[self.tab]
        if not records:
            embed.set_footer(text=f"{self.TABS[self.tab]} · пока пусто")
            return embed
        offset = self.page * PAGE

        def label(item):
            if self.tab == "events":
                return item["title"]
            if self.tab == "kudos":
                return f"⭐ {item['message']}"
            return item["name"]

        menu = discord.ui.Select(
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
                value = ", ".join(CONTRIBUTIONS[role] for role in data["roles"])
                if data["starts"]:
                    value += f" · <t:{data['starts']}:D>"
                groups = ", ".join(escaped(g["name"]) for g in data["groups"])
                if groups:
                    value += "\n" + groups[:650]
            elif self.tab == "characters":
                value = f"{data['emoji']} {escaped(data['story']) or 'История пока не добавлена.'}"
            elif self.tab == "achievements":
                value = f"{data['emoji']} Выдал <@{data['actor_id']}> · <t:{data['granted_at']}:D>"
            else:
                value = f"От <@{data['author_id']}> · {data['day']}\n{escaped(data['message'])}"
            embed.add_field(name=escaped(label(data))[:256], value=value, inline=False)
        return embed


class ProfileGroups(CommunityView):
    async def render(self):
        self.clear_items()
        snapshot = await self.bot.community.profiles.snapshot(self.user_id)
        groups = snapshot["all_groups"]
        all_ids = {group[0] for group in groups}
        selected = all_ids if snapshot["chosen"] is None else set(snapshot["chosen"])
        embed = discord.Embed(
            title="Группы в моей анкете",
            description=(
                "Названия ивентов из выбранных групп попадут в список анкеты. "
                "Общие счётчики учитывают все группы. Пустой выбор скрывает группы на странице."
            ),
            color=COLOR,
        )
        self.page = min(self.page, max(0, (len(groups) - 1) // PAGE))
        show = groups[self.page * PAGE : (self.page + 1) * PAGE]
        if show:
            menu = discord.ui.Select(
                placeholder="Выбери видимые группы",
                min_values=0,
                max_values=len(show),
                row=0,
                options=[
                    discord.SelectOption(label=name[:100], value=str(gid), default=gid in selected)
                    for gid, name in show
                ],
            )

            async def saved(interaction):
                await interaction.response.defer()
                await self.bot.community.profiles.groups(
                    self.user_id,
                    [gid for gid, _ in show],
                    map(int, menu.values),
                    all_groups=all_ids,
                )
                await self.redraw(interaction)

            menu.callback = saved
            self.add_item(menu)
            self.pager(len(groups))
        else:
            embed.description += "\nПосле первого зачтённого ивента здесь появятся группы."
        button = discord.ui.Button(label="Показывать все группы", row=1)

        async def reset(interaction):
            await interaction.response.defer()
            await self.bot.community.profiles.show_all_groups(self.user_id)
            await self.redraw(interaction)

        button.callback = reset
        self.add_item(button)
        return embed


def ratings_field(*, width=1):
    return discord.ui.TextInput(
        max_length=width, placeholder="От 1 до 5" if width == 1 else "Две оценки, например 5 4"
    )


class FeedbackForm(Form, title="Отзыв об ивенте"):
    def __init__(self, bot, event_id, user_id):
        super().__init__()
        self.bot, self.event_id, self.user_id = bot, event_id, user_id
        self.overall = ratings_field()
        self.technical = ratings_field(width=3)
        self.story = ratings_field(width=3)
        self.identity = discord.ui.Select(
            options=[
                discord.SelectOption(label="Анонимно в обсуждении", value="yes", default=True),
                discord.SelectOption(label="Показать моё имя в обсуждении", value="no"),
            ],
        )
        self.comment = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=REVIEW_COMMENT_LIMIT, required=False
        )
        for label, control, text in (
            ("Общая оценка", self.overall, "Одно число от 1 до 5"),
            ("Техника и маппинг", self.technical, "Сначала техника, затем маппинг"),
            ("Сюжет и организация", self.story, "Сначала сюжет, затем организация"),
            ("Видимость имени", self.identity, "В закрытом логе имя сохраняется в любом случае"),
            ("Комментарий", self.comment, None),
        ):
            self.add_item(discord.ui.Label(text=label, component=control, description=text))

    async def on_submit(self, interaction):
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if interaction.guild_id is not None or interaction.user.id != self.user_id or not guild:
            raise UserError("Форма открыта для получателя в личных сообщениях.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await self.bot.community.member(guild, self.user_id):
            raise UserError("Форма доступна участникам сервера.")
        overall = re.fullmatch(r"[1-5]", str(self.overall).strip())
        technical = re.fullmatch(r"([1-5])[ ,/]([1-5])", str(self.technical).strip())
        story = re.fullmatch(r"([1-5])[ ,/]([1-5])", str(self.story).strip())
        if not (overall and technical and story):
            raise UserError(
                "Введи общую оценку 1–5 и по две оценки через пробел в остальных полях."
            )
        scores = [overall[0], technical[1], story[1], technical[2], story[2]]
        await self.bot.community.feedback(
            self.event_id,
            self.user_id,
            self.identity.values[0] == "yes",
            [int(value) for value in scores],
            str(self.comment),
        )
        await interaction.followup.send(
            "Отзыв принят. Julian добавит его в обсуждение.", ephemeral=True
        )


async def card_snapshot(community, card_id):
    row = await community.db.one(
        "SELECT snapshot FROM profiles.public_cards WHERE id=?", (card_id,)
    )
    if not row:
        raise UserError("Эта карточка уже недоступна.")
    snapshot = json.loads(row["snapshot"])
    snapshot["reputation"] = await community.attendance.reputation(snapshot["user_id"])
    return snapshot


async def share_profile(community, channel, card_id, *, requester=None):
    snapshot = await card_snapshot(community, card_id)
    await channel.send(
        content=f"<@{requester}>, анкету разрешили показать." if requester else None,
        embed=profile_embed(snapshot),
        view=entry_view(card_id, ("public_card", "Открыть анкету")),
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
            if interaction.guild_id != bot.config.guild_id:
                raise UserError("Открой карточку на сервере.")
            await interaction.response.defer(ephemeral=True, thinking=True)
            snapshot = await card_snapshot(bot.community, self.subject)
            await ProfileView(bot, interaction.user.id, snapshot).open(interaction)
            return
        if interaction.guild_id is not None:
            raise UserError("Открой это сообщение в ЛС с Julian.")
        guild = bot.get_guild(bot.config.guild_id)
        member = await bot.community.member(guild, interaction.user.id) if guild else None
        if not member:
            raise UserError("Это действие доступно участникам сервера.")
        if self.action == "feedback":
            await interaction.response.send_modal(FeedbackForm(bot, self.subject, member.id))
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if self.action == "attendance":
            await open_attendance(bot, interaction, self.subject)
            return
        if self.action not in ("profile_yes", "profile_no", "profile_preview"):
            raise UserError("Кнопка устарела.")
        row = await bot.db.one(
            "SELECT * FROM profiles.requests WHERE id=? AND owner=? AND state='pending' "
            "AND expires>?",
            (self.subject, member.id, int(time.time())),
        )
        if not row:
            raise UserError("Этот запрос уже закрыт или устарел.")
        if self.action == "profile_preview":
            snapshot = await bot.community.profiles.snapshot(member.id)
            await ProfileView(bot, member.id, snapshot, allow_dm=True).open(interaction)
            return
        consent = self.action == "profile_yes"
        card = None
        if consent:
            snapshot = await bot.community.profiles.snapshot(member.id)
            card = await bot.community.profiles.make_public_card(snapshot)
        await bot.community.profiles.answer(self.subject, member.id, consent=consent, card=card)
        text = "Анкета отправится в канал запроса." if consent else "Запрос отклонён."
        await interaction.followup.send(text, ephemeral=True)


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
