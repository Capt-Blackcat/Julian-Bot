"""Participant catalog and permission-checked case management."""

import time

import discord

from .community_ui import CommunityView, Form
from .domain import UserError
from .moderation import ACTIONS, KINDS, active, can_manage, change, queue_notice, summary
from .ui import consume_confirmation, replace_view


async def require_mod(bot, interaction):
    if not await can_manage(bot, interaction):
        raise UserError("Нужна роль управления модерацией.")


class ModerationPanel(CommunityView):
    async def check(self, interaction):
        await super().check(interaction)
        await require_mod(self.bot, interaction)

    def menu(self, label, options, callback, row):
        menu = discord.ui.Select(placeholder=label, options=options, row=row)

        async def choose(interaction):
            await self.check(interaction)
            await callback(interaction, menu.values[0])

        menu.callback = choose
        self.add_item(menu)

    def button(self, label, callback, row):
        ctrl = discord.ui.Button(label=label, row=row)

        async def click(i):
            await self.check(i)
            await callback(i)

        ctrl.callback = click
        self.add_item(ctrl)


MEMBERSHIP_FILTERS = {
    "current": "На сервере",
    "departed": "Покинули сервер",
    "all": "Все",
}


class PlayerCatalog(ModerationPanel):
    def __init__(self, bot, owner, *, moderation=True):
        super().__init__(bot, owner)
        self.moderation = moderation
        self.membership = "current"
        self.member = None
        self.category = self.penalty = self.watch = ""
        self.minimum = self.maximum = None

    async def check(self, i):
        if self.moderation:
            await super().check(i)
        else:
            from .community_ui import require_staff

            await CommunityView.check(self, i)
            await require_staff(self.bot, i)

    async def render(self):
        guild = self.bot.get_guild(self.bot.config.guild_id)
        now = int(time.time())
        if await self.bot.roles.attendance.refresh_expired(now):
            self.bot.roles.requested = True
        rows = await self.bot.db.rows(
            """WITH ledger AS (
                 SELECT user_id,created,action='absent' OR coalesce(delta,0)<0
                    OR (action='reset' AND manual_until IS NOT NULL) AS listed
                 FROM reputation_actions WHERE :mod OR action IN ('present','absent','excused')
               UNION ALL
                 SELECT c.user_id,coalesce(max(h.created),c.created),
                    c.kind!='watch' OR (c.closed IS NULL AND (c.until IS NULL OR c.until>:now))
                 FROM moderation_cases c LEFT JOIN moderation_history h ON h.case_id=c.id
                 WHERE :mod GROUP BY c.id
               UNION ALL
                 SELECT user_id,0,strikes>0 OR (:mod AND score<0) FROM reputation
               ), listed AS (
                 SELECT user_id,max(created) AS latest FROM ledger GROUP BY user_id
                 HAVING max(listed)
               )
               SELECT u.user_id,u.latest,coalesce(r.score,0) AS score,
                      coalesce(r.strikes,0) AS strikes,r.blocked_until,
                      EXISTS(SELECT 1 FROM moderation_cases c
                        WHERE :mod AND c.user_id=u.user_id AND c.kind='watch'
                        AND c.closed IS NULL AND (c.until IS NULL OR c.until>:now)) AS watching,
                      (SELECT count(*) FROM moderation_cases c WHERE :mod AND c.user_id=u.user_id
                        AND c.kind='violation' AND c.closed IS NULL) AS violations,
                      (SELECT count(*) FROM moderation_cases c WHERE :mod AND c.user_id=u.user_id
                        AND c.kind IN ('warning','points','ban') AND c.closed IS NULL
                        AND (c.until IS NULL OR c.until>:now)) AS penalties
               FROM listed u LEFT JOIN reputation r ON r.user_id=u.user_id
               WHERE (:uid IS NULL OR u.user_id=:uid)
                 AND (:minimum IS NULL OR coalesce(r.score,0)>=:minimum)
                 AND (:maximum IS NULL OR coalesce(r.score,0)<=:maximum)
                 AND (:category='' OR EXISTS (SELECT 1 FROM moderation_cases c
                     WHERE c.user_id=u.user_id AND c.kind='violation'
                     AND (c.category_key=:category
                          OR :category='*' OR (:category='-' AND c.category=''))))
                 AND (:penalty='' OR EXISTS (SELECT 1 FROM moderation_cases c
                     WHERE c.user_id=u.user_id AND c.kind=:penalty))
                 AND (:watch='' OR watching=(:watch='active'))
               ORDER BY u.latest DESC,u.user_id""",
            dict(
                mod=self.moderation,
                now=now,
                uid=self.member,
                minimum=self.minimum,
                maximum=self.maximum,
                category=self.category.casefold(),
                penalty=self.penalty,
                watch=self.watch,
            ),
        )
        # A cold gateway cache does not mean an account has left the server.
        if rows and not getattr(guild, "chunked", True):
            member_ids = {row["user_id"] for row in rows}
            members = {
                member.id: member
                async for member in guild.fetch_members(limit=None)
                if member.id in member_ids
            }
        else:
            members = {row["user_id"]: guild.get_member(row["user_id"]) for row in rows}
        if self.membership != "all":
            current = self.membership == "current"
            rows = [row for row in rows if (members.get(row["user_id"]) is not None) == current]
        self.page = min(self.page, max(0, (len(rows) - 1) // 10))
        shown = rows[self.page * 10 : self.page * 10 + 10]
        self.clear_items()
        embed = discord.Embed(title="⚖️ Список плохих детей", color=0xA878FF)
        embed.description = (
            "Последние изменения · только ADM"
            if self.moderation
            else "Доступные организатору сведения о явке"
        )
        for row in shown:
            status = f"Баланс {row['score']} · неявок {row['strikes']}"
            if row["blocked_until"] and row["blocked_until"] > now:
                status += f" · ограничен до <t:{row['blocked_until']}:d>"
            if self.moderation:
                status += f" · нарушений {row['violations']} · наказаний {row['penalties']}"
                if row["watching"]:
                    status += " · 👁 Под наблюдением"
            label = "Участник" if members.get(row["user_id"]) is not None else "Покинул сервер"
            embed.add_field(name=label, value=f"<@{row['user_id']}>\n{status}", inline=False)
        if not shown:
            embed.add_field(
                name="По этим условиям никого нет", value="Уточни фильтр или открой участника."
            )
        filters = [
            self.category,
            KINDS.get(self.penalty),
            self.watch,
            self.member,
            self.minimum,
            self.maximum,
        ]
        embed.set_footer(
            text=f"{MEMBERSHIP_FILTERS[self.membership]} · стр. {self.page + 1} · всего {len(rows)}"
            + (" · фильтры включены" if any(v is not None and v != "" for v in filters) else "")
        )

        async def open_member(i, value):
            if self.moderation:
                await replace_view(i, CasePanel(self.bot, self.user_id, int(value), catalog=self))
            else:
                await replace_view(i, AttendanceTools(self, int(value)))

        if shown:
            self.menu(
                "Открыть карточку из списка",
                [
                    discord.SelectOption(
                        label=getattr(
                            members.get(row["user_id"]), "display_name", str(row["user_id"])
                        )[:100],
                        description="Покинул сервер"
                        if members.get(row["user_id"]) is None
                        else None,
                        value=str(row["user_id"]),
                    )
                    for row in shown
                ],
                open_member,
                0,
            )
        lookup = discord.ui.UserSelect(placeholder="Открыть карточку любого участника", row=1)

        async def lookup_member(i):
            await self.check(i)
            member = lookup.values[0]
            if member.bot:
                raise UserError("Выбери участника сервера.")
            await open_member(i, member.id)

        lookup.callback = lookup_member
        self.add_item(lookup)

        async def filter_membership(i, value):
            self.membership = value
            self.page = 0
            await replace_view(i, self)

        self.menu(
            "Присутствие на сервере",
            [
                discord.SelectOption(label=label, value=key, default=self.membership == key)
                for key, label in MEMBERSHIP_FILTERS.items()
            ],
            filter_membership,
            3,
        )

        async def filters_dialog(i):
            await i.response.send_modal(ModerationFilters(self))

        async def clear(i):
            self.member = self.minimum = self.maximum = None
            self.category = self.penalty = self.watch = ""
            self.membership = "current"
            self.page = 0
            await replace_view(i, self)

        self.button("🔎 Фильтры", filters_dialog, 2)
        self.button("Очистить", clear, 2)
        for label, step in (("⬅️", -1), ("➡️", 1)):
            if 0 <= (self.page + step) * 10 < len(rows):

                async def flip(i, delta=step):
                    self.page += delta
                    await replace_view(i, self)

                self.button(label, flip, 2)
        return embed


class ModerationFilters(Form, title="Фильтры списка"):
    def __init__(self, panel):
        super().__init__(timeout=300)
        self.panel = panel
        self.member = discord.ui.UserSelect(
            min_values=0,
            required=False,
            default_values=[
                discord.SelectDefaultValue(
                    id=panel.member, type=discord.SelectDefaultValueType.user
                )
            ]
            if panel.member
            else [],
        )
        self.add_item(discord.ui.Label(text="Участник", component=self.member))
        self.range = discord.ui.TextInput(
            label="Диапазон баланса",
            placeholder="Например, 20..39",
            required=False,
            default=(
                f"{panel.minimum if panel.minimum is not None else ''}.."
                f"{panel.maximum if panel.maximum is not None else ''}"
            ),
            max_length=30,
        )
        self.add_item(self.range)
        if panel.moderation:
            self.category = discord.ui.TextInput(
                label="Тип нарушения",
                placeholder="Название типа, * любой, - без типа",
                required=False,
                default=panel.category,
                max_length=60,
            )
            self.add_item(self.category)
            self.penalty = discord.ui.Select(
                options=[
                    discord.SelectOption(
                        label=label, value=key or "all", default=key == panel.penalty
                    )
                    for key, label in (
                        ("", "Все"),
                        *((k, KINDS[k]) for k in ("warning", "points", "ban")),
                    )
                ]
            )
            self.watch = discord.ui.Select(
                options=[
                    discord.SelectOption(
                        label=label, value=key or "all", default=key == panel.watch
                    )
                    for key, label in (
                        ("", "Все"),
                        ("active", "Активно"),
                        ("inactive", "Нет активного"),
                    )
                ]
            )
            self.add_item(discord.ui.Label(text="Наказание", component=self.penalty))
            self.add_item(discord.ui.Label(text="Наблюдение", component=self.watch))

    async def on_submit(self, i):
        p = self.panel
        await p.check(i)
        raw = str(self.range).strip()
        try:
            lo, hi = (int(value) if value.strip() else None for value in (raw or "..").split(".."))
        except ValueError as exc:
            raise UserError("Укажи диапазон через две точки, например -10..0 или ..-1.") from exc
        if any(v is not None and abs(v) > 2**31 for v in (lo, hi)):
            raise UserError("Границы баланса слишком велики.")
        if lo is not None and hi is not None and lo > hi:
            raise UserError("Нижняя граница баланса больше верхней.")
        if self.member.values and self.member.values[0].bot:
            raise UserError("Выбери участника сервера.")
        p.member = self.member.values[0].id if self.member.values else None
        p.minimum, p.maximum = lo, hi
        if p.moderation:
            p.category = " ".join(str(self.category).split())
            p.penalty = "" if self.penalty.values[0] == "all" else self.penalty.values[0]
            p.watch = "" if self.watch.values[0] == "all" else self.watch.values[0]
        p.page = 0
        await replace_view(i, p)


async def attendance_stats(bot, uid):
    row = await bot.db.one(
        """SELECT count(*) FILTER(WHERE status='present') AS present,
                  count(*) FILTER(WHERE status='absent') AS absent,
                  count(*) FILTER(WHERE status='excused') AS excused
           FROM (SELECT status FROM attendance WHERE user_id=?
                 UNION ALL SELECT status FROM manual_marks WHERE user_id=?)""",
        (uid, uid),
    )
    late = await bot.db.one(
        """SELECT count(*) AS n FROM reputation_actions WHERE user_id=?
        AND voided_at IS NULL AND (source_key LIKE 'late:%'
        OR (source_key LIKE 'decline:%' AND (rule_key='late' OR delta<0)))""",
        (uid,),
    )
    return (
        f"Явка · пришёл {row['present']} · неявки {row['absent']} · уважительные {row['excused']}"
        f" · поздние отказы {late['n']}"
    )


class AttendanceTools(CommunityView):
    def __init__(self, parent, uid):
        super().__init__(parent.bot, parent.user_id)
        self.parent, self.uid = parent, uid
        self.moderation = getattr(parent, "moderation", True)

    async def check(self, i):
        await self.parent.check(i)

    async def render(self):
        from .attendance import ATTENDANCE_LABELS, reputation_text
        from .community_ui import ReputationEdit
        from .ui import add_back_button, escaped

        self.clear_items()
        state = await self.bot.roles.attendance.reputation(self.uid)
        stats = await attendance_stats(self.bot, self.uid)
        embed = discord.Embed(
            title="📋 Явка и ограничения",
            color=0xA878FF,
            description=f"<@{self.uid}>\n{reputation_text(state)}\n\n{stats}",
        )
        marks = await self.bot.db.rows(
            """SELECT a.event_id,a.status,e.title,a.happened_at
               FROM attendance a JOIN events e ON e.id=a.event_id WHERE a.user_id=?
               UNION ALL SELECT NULL,status,reason,happened_at FROM manual_marks WHERE user_id=?
               ORDER BY 4 DESC LIMIT 10""",
            (self.uid, self.uid),
        )
        for mark in marks:
            embed.add_field(
                name=f"{ATTENDANCE_LABELS[mark['status']]} · {escaped(mark['title'])}"[:256],
                value=f"<t:{mark['happened_at']}:d>",
                inline=False,
            )
        correction = discord.ui.Button(label="Записать или исправить явку", emoji="📋", row=0)

        async def edit(i):
            await self.check(i)
            await i.response.send_modal(AttendanceCorrection(self))

        correction.callback = edit
        self.add_item(correction)
        if self.moderation:
            restriction = discord.ui.Button(label="Ограничение за неявки", emoji="⏳", row=0)

            async def reset(i):
                await self.check(i)
                await i.response.send_modal(ReputationEdit(self, self.uid))

            restriction.callback = reset
            self.add_item(restriction)
        add_back_button(self, self.parent, label="Назад", row=1)
        return embed


class AttendanceCorrection(Form, title="Записать или исправить явку"):
    def __init__(self, panel):
        super().__init__(timeout=300)
        from .attendance import ATTENDANCE_LABELS

        self.panel = panel
        self.mark = discord.ui.Select(
            options=[
                discord.SelectOption(label=label, value=key)
                for key, label in (
                    ATTENDANCE_LABELS
                    | ({"late": "🟡 Поздний отказ"} if getattr(panel, "moderation", True) else {})
                ).items()
            ]
        )
        self.event = discord.ui.TextInput(
            label="Номер события Julian",
            required=False,
            max_length=18,
            placeholder="Пусто для встречи вне Julian",
        )
        self.day = discord.ui.TextInput(
            label="Дата внешней встречи",
            required=False,
            max_length=10,
            placeholder="ГГГГ-ММ-ДД. Пусто — сегодня",
        )
        self.reason = discord.ui.TextInput(
            label="Причина или название внешней встречи", max_length=240
        )
        self.add_item(discord.ui.Label(text="Отметка", component=self.mark))
        self.notify = discord.ui.Checkbox(default=False)
        self.add_item(discord.ui.Label(text="Уведомить в ЛС", component=self.notify))
        for field in (self.event, self.day, self.reason):
            self.add_item(field)

    async def on_submit(self, i):
        panel = self.panel
        await panel.check(i)
        event, day = str(self.event).strip(), str(self.day).strip()
        if event and (not event.isascii() or not event.isdecimal() or not int(event)):
            raise UserError("Введи номер события или оставь поле пустым.")
        if event and day:
            raise UserError("Дата нужна только для встречи вне Julian.")
        await i.response.defer()
        attendance = panel.bot.roles.attendance
        args = (self.mark.values[0], str(self.reason))
        if args[0] == "late":
            if not getattr(panel, "moderation", True):
                raise UserError("Нужны полномочия модератора.")
            await attendance.late_mark(
                panel.uid,
                panel.user_id,
                int(event) if event else None,
                day,
                args[1],
                panel.bot.config.timezone,
                notify=self.notify.value,
            )
        elif event:
            await attendance.correct(
                int(event), panel.uid, panel.user_id, *args, notify=self.notify.value
            )
        else:
            await attendance.manual_mark(
                panel.uid,
                panel.user_id,
                *args,
                i.id,
                panel.bot.config.timezone,
                day or None,
                notify=self.notify.value,
            )
        panel.bot.roles.requested = True
        await panel.redraw(i)


async def show_reputation_preview(
    i,
    bot,
    actor,
    uid,
    delta,
    reason,
    apply,
    panel=None,
    days=None,
    *,
    allow_dm=False,
    temporary=False,
    notice=None,
):
    from dataclasses import asdict

    from .attendance import reputation_text
    from .domain import clean_entry
    from .reputation import snapshot

    reason = clean_entry(reason, 400, "Причина")
    if not delta:
        raise UserError("Укажи изменение кроме нуля.")
    now = int(time.time())
    async with bot.db.lock:
        current, cfg, _ = await snapshot(bot.db.conn, uid, now)
        result, _, _ = await snapshot(bot.db.conn, uid, now, proposed=delta, temporary=temporary)
    restriction = (
        "Действующее глобальное ограничение сохранится."
        if current.blocked_until
        else "На допуск к событиям влияет рассчитанный статус."
    )
    recovery = (
        f"Восстановление · +{cfg['recovery_points']} за {cfg['recovery_days']} дн. "
        f"без нарушений, до {cfg['recovery_ceiling']}. Активные санкции ставят его на паузу."
    )
    if days:
        recovery += f" Штраф действует {days} дн."
    embed = discord.Embed(
        title="Проверка изменения репутации",
        description=(
            f"<@{uid}> · {current.score} → **{result.score}** ({delta:+d})\n"
            f"{reputation_text(asdict(result))}\n{restriction}\n{recovery}\n\n"
            f"Причина · {discord.utils.escape_markdown(reason)}"
        ),
        color=0xA878FF,
    )
    if notice is not None:
        embed.add_field(
            name="Уведомление",
            value="Отправить участнику в ЛС после сохранения" if notice else "Без сообщения в ЛС",
        )
    preview = ReputationPreview(bot, actor, current, apply, panel, allow_dm)
    if panel and getattr(i, "message", None):
        await i.edit_original_response(embed=embed, view=preview)
        return
    await i.followup.send(
        embed=embed,
        view=preview,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


class ReputationPreview(ModerationPanel):
    def __init__(self, bot, actor, expected, apply, parent, allow_dm=False):
        super().__init__(bot, actor)
        self.expected, self.apply, self.parent = expected, apply, parent
        if not allow_dm:
            self.remove_item(self.confirm_dm)
        if parent:
            from .ui import add_back_button

            add_back_button(self, parent, label="Отмена", row=1)

    async def commit(self, i, notify):
        await self.check(i)
        if not await consume_confirmation(self, i):
            return
        await self.check(i)
        if notify:
            await self.apply(self.expected, notify=True)
        else:
            await self.apply(self.expected)
        if self.parent is None:
            await i.edit_original_response(content="Баланс изменён.", embed=None, view=None)
        else:
            await self.parent.redraw(i)

    @discord.ui.button(label="Сохранить", style=discord.ButtonStyle.primary)
    async def confirm(self, i, button):
        await self.commit(i, False)

    @discord.ui.button(label="Сохранить и отправить в ЛС", style=discord.ButtonStyle.secondary)
    async def confirm_dm(self, i, button):
        await self.commit(i, True)


class CasePanel(ModerationPanel):
    def __init__(self, bot, owner, uid, *, catalog=None):
        super().__init__(bot, owner)
        self.uid, self.selected = uid, None
        self.catalog = catalog

    async def to_catalog(self, interaction):
        await replace_view(interaction, self.catalog or PlayerCatalog(self.bot, self.user_id))

    async def render(self):
        from .access import staff
        from .attendance import reputation_text
        from .reputation_ui import load_rules

        rows = await self.bot.db.rows(
            "SELECT * FROM moderation_cases WHERE user_id=? ORDER BY created DESC,id DESC",
            (self.uid,),
        )
        timeline = await user_timeline(self.bot.db, self.uid, self.page * 4, limit=5)
        self.clear_items()
        now = int(time.time())
        active_cases = [row for row in rows if active(row, now)]
        watches = [row for row in active_cases if row["kind"] == "watch"]
        violations = [row for row in active_cases if row["kind"] == "violation"]
        restrictions = sum(row["kind"] in ("ban", "warning", "points") for row in active_cases)
        record = await self.bot.roles.attendance.reputation(self.uid)
        stats = await attendance_stats(self.bot, self.uid)
        guild = self.bot.get_guild(self.bot.config.guild_id)
        actor, member = guild.get_member(self.user_id), guild.get_member(self.uid)
        membership = (
            "" if member else " · покинул сервер" if getattr(guild, "chunked", True) else ""
        )
        embed = discord.Embed(
            title="⚖️ Карточка участника",
            description=f"<@{self.uid}>{membership}\n{reputation_text(record)}\n\n{stats}",
            color=0xA878FF,
        )
        embed.add_field(
            name="Сейчас",
            value=f"Наблюдений **{len(watches)}** · нарушений **{len(violations)}** "
            f"· наказаний **{restrictions}**",
            inline=False,
        )
        if member and actor and staff(guild, actor, self.bot.config.organizer_role_id):
            roles = " ".join(f"<@&{role.id}>" for role in member.roles if role.id != guild.id)
            if roles:
                embed.add_field(name="Роли на сервере", value=roles[:620], inline=False)
        rows.sort(key=lambda r: not active(r, now))
        shown = rows[self.page * 5 : self.page * 5 + 5]
        for case in shown:
            status = "действует" if active(case, now) else "закрыто"
            author = f"<@{case['actor_id']}>" if case["actor_id"] else "Система"
            body = f"{summary(case)} · {author}"
            color = "⚪" if case["kind"] == "watch" else "🔴"
            if case["category"]:
                body += f"\nТип · {discord.utils.escape_markdown(case['category'])}"
            embed.add_field(
                name=f"{color} #{case['id']} · {status} · <t:{case['created']}:d>",
                value=body[:420],
                inline=False,
            )
        if timeline:
            for item in timeline[:4]:
                title, body = timeline_text(item)
                embed.add_field(name=f"История · {title}"[:140], value=body[:480], inline=False)
        elif not rows:
            embed.add_field(name="История", value="Записей пока нет.", inline=False)

        async def watch(i):
            await i.response.send_modal(CaseForm(self, "watch", None))

        async def add_violation(i):
            entries = await load_rules(self.bot.db, "violation")
            await i.response.send_modal(CaseForm(self, "violation", None, entries=entries))

        async def remove_violation(i):
            if not violations:
                raise UserError("Активных нарушений нет.")
            if len(violations) == 1:
                await i.response.send_modal(CaseForm(self, "void", violations[0]))
            else:
                await i.response.send_modal(CaseForm(self, "void", None, choices=violations))

        self.button("Наблюдение", watch, 0)
        self.button("+ Нарушение", add_violation, 0)
        self.button("- Нарушение", remove_violation, 0)
        self.children[-1].disabled = not violations
        self.button("К списку", self.to_catalog, 1)
        for label, direction, enabled in (
            ("←", -1, self.page > 0),
            ("→", 1, len(rows) > (self.page + 1) * 5 or len(timeline) > 4),
        ):
            if enabled:

                async def flip(i, step=direction):
                    self.page += step
                    self.selected = None
                    await replace_view(i, self)

                self.button(label, flip, 1)
        lookup = discord.ui.UserSelect(placeholder="Найти другого участника", row=2)

        async def switch(i):
            await self.check(i)
            member = lookup.values[0]
            if member.bot:
                raise UserError("Выбери участника сервера.")
            await replace_view(
                i, CasePanel(self.bot, self.user_id, member.id, catalog=self.catalog)
            )

        lookup.callback = switch
        self.add_item(lookup)
        case = next((r for r in shown if r["id"] == self.selected), None)
        if shown:

            async def select(i, value):
                self.selected = int(value)
                await replace_view(i, self)

            self.menu(
                "Выбрать запись",
                [
                    discord.SelectOption(
                        label=f"#{r['id']} {KINDS[r['kind']]}",
                        value=str(r["id"]),
                        default=case == r,
                    )
                    for r in shown
                ],
                select,
                3,
            )
        operations = []
        if case and active(case, int(time.time())):
            if case["kind"] in ("watch", "violation"):
                operations.append(("edit", "Изменить запись"))
            operations.append(("note", "Добавить заметку или доказательство"))
            if case["kind"] == "watch":
                operations.append(("convert", "Подтвердить нарушение"))
            if case["kind"] == "violation":
                operations.extend((k, KINDS[k]) for k in ("warning", "points", "ban"))
            else:
                operations.append(("extend", "Продлить срок"))
            operations.append(
                ("void", "Аннулировать нарушение")
                if case["kind"] == "violation"
                else ("close", "Снять")
            )

        async def act(i, value):
            if value == "history":
                return await history(i)
            if value == "notify":
                return await notify(i)
            from .reputation_ui import load_rules

            entries = (
                await load_rules(self.bot.db, "violation")
                if value in ("violation", "convert")
                else []
            )
            await i.response.send_modal(
                CaseForm(
                    self,
                    value,
                    case if value not in ("watch", "violation") else None,
                    entries=entries,
                )
            )

        if case:

            async def history(i):
                await replace_view(i, History(self, case))

            operations.append(("history", "История записи"))
            if case["kind"] != "watch":

                async def notify(i):
                    view = ConfirmDM(self, case)
                    await i.response.send_message(
                        "Отправить участнику в ЛС?\n" + summary(case),
                        view=view,
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )

                operations.append(("notify", "Уведомить в ЛС"))
            self.menu(
                f"Запись #{case['id']}",
                [discord.SelectOption(label=v, value=k) for k, v in operations],
                act,
                4,
            )

        async def open_timeline(i):
            await replace_view(i, PlayerHistory(self))

        self.button("История и отмена", open_timeline, 0)

        async def edit_balance(i):
            from .community_ui import BalanceEdit

            await i.response.send_modal(BalanceEdit(self.bot, self.user_id, self.uid, i.id, self))

        async def marks(i):
            await replace_view(i, AttendanceTools(self, self.uid))

        self.button("Баланс", edit_balance, 0)
        self.button("Явка и отказы", marks, 1)
        if member and actor and staff(guild, actor, self.bot.config.organizer_role_id):

            async def profile(i):
                from .community_ui import require_staff
                from .players import PlayerView

                await require_staff(self.bot, i)
                await replace_view(i, PlayerView(self.bot, self.user_id, member))

            self.button("Профиль", profile, 1)

        return embed


async def user_timeline(db, uid, offset, *, limit=4):
    return await db.rows(
        """
        WITH case_history AS (
            SELECT h.*,c.kind,c.category,
                (SELECT a.id FROM reputation_actions a
                 WHERE a.user_id=c.user_id AND h.action IN ('create','convert')
                   AND a.source_key IN ('case:'||c.id,'case-points:'||c.id)
                   AND a.created=h.created
                   AND coalesce(a.actor_id,0)=coalesce(h.actor_id,0)
                 ORDER BY a.id LIMIT 1) AS ledger_id
            FROM moderation_history h JOIN moderation_cases c ON c.id=h.case_id
            WHERE c.user_id=?
        )
        SELECT a.id,a.created,a.actor_id,a.reason AS text,a.action,a.event_id,0 AS mod,
            a.delta,a.manual_until,a.rule_name,a.rule_key,a.voided_at,a.void_reason,
            a.source_key,a.occurred_at,NULL AS category
            FROM reputation_actions a WHERE a.user_id=?
            AND NOT EXISTS (SELECT 1 FROM case_history h WHERE h.ledger_id=a.id)
        UNION ALL SELECT h.id,h.created,h.actor_id,h.detail,h.kind||' · '||h.action,
            h.case_id,1,coalesce(a.delta,0),NULL,a.rule_name,NULL,a.voided_at,a.void_reason,
            NULL,NULL,CASE WHEN h.action IN ('create','convert') THEN h.category END
            FROM case_history h LEFT JOIN reputation_actions a ON a.id=h.ledger_id
        ORDER BY created DESC,mod DESC,id DESC LIMIT ? OFFSET ?
    """,
        (uid, uid, limit, offset),
    )


def timeline_text(r):
    from .attendance import ATTENDANCE_LABELS

    author = f"<@{r['actor_id']}>" if r["actor_id"] else "Система"
    if r["mod"]:
        kind, op = r["action"].split(" · ")
        name = f"{KINDS[kind]} #{r['event_id']} · {ACTIONS[op]}"
        if r["delta"]:
            name += f" · {r['delta']:+d}"
        if r["voided_at"]:
            name += " · отменено"
    else:
        name = r["rule_name"] or ATTENDANCE_LABELS.get(
            r["action"],
            {"balance": "Баланс", "reset": "Ограничение"}.get(r["action"], r["action"]),
        )
        if r["delta"]:
            name += f" · {r['delta']:+d}"
        if r["event_id"]:
            name += f" · событие #{r['event_id']}"
        if r["voided_at"]:
            name += " · отменено"
    if r["mod"]:
        name = ("⚪ " if kind == "watch" else "🔴 ") + name
    elif (r["rule_key"] or "").startswith("absent") or r["action"] == "absent":
        name = "🟠 " + name
    elif (
        r["rule_key"] == "late"
        or (r.get("source_key") or "").startswith(("late:", "decline:"))
        and r["delta"] < 0
    ):
        name = "🟡 " + name
    elif (r.get("source_key") or "").startswith("case"):
        name = "🔴 " + name
    detail = r["text"] or ""
    if r.get("category"):
        detail += f"\nТип (текущий) · {r['category']}"
    if r.get("occurred_at") and r["occurred_at"] != r["created"]:
        detail += f" · дата события <t:{r['occurred_at']}:d>"
    if r["void_reason"]:
        detail += f"\nПричина отмены · {r['void_reason']}"
    return name, f"{author} · <t:{r['created']}:f>\n{discord.utils.escape_markdown(detail)}"


class PlayerHistory(ModerationPanel):
    def __init__(self, parent):
        super().__init__(parent.bot, parent.user_id)
        self.parent = parent
        self.uid = parent.uid

    async def render(self):
        self.clear_items()
        rows = await user_timeline(self.bot.db, self.uid, self.page * 3)
        e = discord.Embed(title="История участника", description=f"<@{self.parent.uid}>")
        for r in rows[:3]:
            name, detail = timeline_text(r)
            e.add_field(
                name=name,
                value=detail[:1000],
                inline=False,
            )
        notices = [
            r
            for r in rows[:3]
            if not r["mod"]
            and not r["voided_at"]
            and (
                r["action"] in ("balance", "reset", "present", "absent", "excused")
                or r["rule_key"] == "balance"
            )
        ]
        if notices:

            async def confirm(i, value):
                r = next(r for r in notices if r["id"] == int(value))
                await i.response.send_message(
                    "Отправить участнику причину изменения?\n"
                    + discord.utils.escape_markdown(r["text"]),
                    view=ConfirmDM(self.parent, r, legacy=True),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

            self.menu(
                "Уведомить о корректировке в ЛС",
                [
                    discord.SelectOption(
                        label=f"#{r['id']} · {r['text']}"[:100], value=str(r["id"])
                    )
                    for r in notices
                ],
                confirm,
                0,
            )
        reversible = [
            r
            for r in rows[:3]
            if r["rule_key"]
            and not r["voided_at"]
            and r["rule_key"] not in ("recovery", "case_points")
            and not (r["source_key"] or "").startswith("case:")
        ]
        if reversible:
            from .reputation_ui import VoidAward

            async def void(i, value):
                await i.response.send_modal(VoidAward(self, int(value)))

            self.menu(
                "Отменить начисление",
                [
                    discord.SelectOption(
                        label=f"#{r['id']} · {r['rule_name']}"[:100], value=str(r["id"])
                    )
                    for r in reversible
                ],
                void,
                2,
            )
        for label, step, enabled in (("Новее", -1, self.page > 0), ("Старее", 1, len(rows) > 3)):
            if enabled:

                async def flip(i, step=step):
                    self.page += step
                    await replace_view(i, self)

                self.button(label, flip, 1)

        async def back(i):
            await replace_view(i, self.parent)

        self.button("К участнику", back, 1)
        return e


class History(ModerationPanel):
    def __init__(self, parent, case):
        super().__init__(parent.bot, parent.user_id)
        self.parent, self.case = parent, case

    async def render(self):
        self.clear_items()
        rows = await self.bot.db.rows(
            "SELECT * FROM moderation_history WHERE case_id=? ORDER BY id DESC LIMIT 2 OFFSET ?",
            (self.case["id"], self.page),
        )
        e = discord.Embed(title=f"История #{self.case['id']}")
        if rows:
            r = rows[0]
            author = f"<@{r['actor_id']}>" if r["actor_id"] else "Система"
            e.description = (
                f"{ACTIONS[r['action']]} · {author} · <t:{r['created']}:f>\n"
                + discord.utils.escape_markdown(r["detail"])
            )
        for label, step, enabled in (("Новее", -1, self.page > 0), ("Старее", 1, len(rows) > 1)):
            if enabled:

                async def flip(i, step=step):
                    self.page += step
                    await replace_view(i, self)

                self.button(label, flip, 0)

        async def back(i):
            await replace_view(i, self.parent)

        self.button("К участнику", back, 1)
        return e


class CaseForm(Form):
    def __init__(self, panel, operation, case, *, entries=(), choices=()):
        super().__init__(title=KINDS.get(operation, ACTIONS.get(operation, "Запись")))
        self.panel, self.operation, self.case = panel, operation, case
        self.choices = {str(row["id"]): row for row in choices}
        self.case_number = self.notify = self.note = None
        if choices:
            self.case_number = discord.ui.TextInput(
                label="Номер нарушения",
                placeholder="Номер записи из карточки",
                max_length=18,
            )
            self.add_item(self.case_number)
        self.entries = {r["key"]: r for r in entries}
        self.rule = None
        self.reason = discord.ui.TextInput(
            label="Причина", max_length=400, default=case["reason"] if operation == "edit" else None
        )
        self.add_item(self.reason)
        if operation not in ("violation", "convert"):
            self.note = discord.ui.TextInput(
                label="Служебная заметка или доказательства",
                required=False,
                max_length=1200,
                style=discord.TextStyle.paragraph,
            )
            self.add_item(self.note)
        if operation not in ("watch", "note") and (
            not case or case["kind"] != "watch" or operation == "convert"
        ):
            self.notify = discord.ui.Checkbox(default=False)
            self.add_item(
                discord.ui.Label(
                    text="Уведомить участника в ЛС",
                    description="После сохранения Julian отправит причину и текущую репутацию.",
                    component=self.notify,
                )
            )
        self.days = self.points = self.visibility = self.category = None
        if operation in ("watch", "ban", "extend", "points", "warning"):
            self.days = discord.ui.TextInput(
                label="Срок в днях", required=operation in ("ban", "extend"), max_length=4
            )
            self.add_item(self.days)
        if operation == "points":
            self.points = discord.ui.TextInput(label="Сколько баллов снять", max_length=5)
            self.add_item(self.points)
        if operation == "edit" and case["kind"] == "violation":
            self.category = discord.ui.TextInput(
                label="Тип нарушения", default=case["category"], required=False, max_length=60
            )
            self.add_item(self.category)
        if operation in ("violation", "convert"):
            self.category = discord.ui.TextInput(
                label="Тип нарушения",
                placeholder="Например, нарушение правил чата",
                required=False,
                max_length=60,
            )
            self.add_item(self.category)
            self.visibility = discord.ui.Select(
                options=[
                    discord.SelectOption(
                        label="Только для модераторов", value="private", default=True
                    ),
                    discord.SelectOption(label="Показывать в репутации", value="public"),
                ]
            )
            self.add_item(discord.ui.Label(text="Видимость нарушения", component=self.visibility))
            if entries:
                from .reputation_ui import rule_picker

                self.rule = rule_picker(
                    [*entries, {"name": "Без списания", "key": "none", "delta": 0}],
                    selected=entries[0]["key"],
                )
                self.add_item(discord.ui.Label(text="Штраф", component=self.rule))

    async def search_access(self, i):
        await self.panel.check(i)

    async def on_submit(self, i):
        p = self.panel
        await p.check(i)
        try:
            days = int(str(self.days)) if self.days and str(self.days) else None
            points = int(str(self.points)) if self.points else None
        except ValueError as exc:
            raise UserError("Срок и баллы вводятся целым числом.") from exc
        op = self.operation
        case = self.case
        if self.case_number is not None:
            number = str(self.case_number).strip().removeprefix("#")
            case = self.choices.get(number)
            if not case:
                raise UserError("Введи номер действующего нарушения из карточки.")
        key = self.rule.values[0] if self.rule else None
        values = dict(
            reputation_rule=key,
            reputation_delta=self.entries.get(key, {}).get("delta"),
            kind="violation" if op == "convert" else op,
            case_id=case["id"] if case else None,
            expected=case["revision"] if case else None,
            notify=self.notify.value if self.notify is not None else None,
            days=days,
            amount=points,
            public=bool(self.visibility and self.visibility.values == ["public"]),
            note=str(self.note) if self.note is not None else "",
            category=str(self.category) if self.category else "",
        )
        token, reason = i.id, str(self.reason)

        async def apply(expected=None):
            p.selected = await change(
                p.bot.db,
                p.uid,
                p.user_id,
                token,
                "create" if op in KINDS else op,
                reason,
                expected_reputation=expected,
                **values,
            )
            p.page = 0
            if op in ("ban", "points", "close", "void", "extend", "violation", "convert"):
                p.bot.roles.requested = True

        if op == "points" and (points is None or not 1 <= points <= 10000):
            raise UserError("Укажи от 1 до 10000 баллов.")
        delta = -points if op == "points" else self.entries.get(key, {}).get("delta", 0)
        if delta:
            await i.response.defer(ephemeral=True, thinking=not bool(getattr(i, "message", None)))
            await show_reputation_preview(
                i,
                p.bot,
                p.user_id,
                p.uid,
                delta,
                reason,
                apply,
                p,
                days,
                temporary=op == "points",
                notice=values["notify"],
            )
            return
        await i.response.defer()
        await p.check(i)
        await apply()
        await p.redraw(i)


class ConfirmDM(ModerationPanel):
    def __init__(self, panel, case, *, legacy=False):
        super().__init__(panel.bot, panel.user_id)
        self.case, self.uid, self.legacy = case, panel.uid, legacy

    @discord.ui.button(label="Подтвердить отправку", style=discord.ButtonStyle.primary)
    async def confirm(self, i, button):
        await self.check(i)
        if await consume_confirmation(self, i):
            if self.legacy:
                from .community_db import enqueue

                async with self.bot.db.transaction() as conn:
                    await enqueue(
                        conn,
                        f"rep-manual:{self.case['id']}"
                        if self.case.get("rule_key") == "balance"
                        else f"rep-manual-dm:{self.case['id']}",
                        "reputation_manual_dm"
                        if self.case.get("rule_key") == "balance"
                        else "moderation_legacy",
                        self.case["id"],
                        self.uid,
                        actor=self.user_id,
                    )
                    if self.case["action"] == "present" and self.case.get("event_id"):
                        from .domain import fetch_one

                        event_id = self.case["event_id"]
                        closure = await fetch_one(
                            conn,
                            "SELECT feedback_thread FROM event_closures WHERE event_id=?",
                            (event_id,),
                        )
                        if closure and closure["feedback_thread"]:
                            await enqueue(
                                conn,
                                f"review-dm:{event_id}:{self.uid}",
                                "review_dm",
                                event_id,
                                self.uid,
                            )
            else:
                await queue_notice(
                    self.bot.db,
                    self.case["user_id"],
                    self.case["id"],
                    self.case["revision"],
                    self.user_id,
                )
            await i.edit_original_response(content="Уведомление поставлено в очередь.", view=None)
