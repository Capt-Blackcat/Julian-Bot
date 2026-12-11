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


class PlayerCatalog(ModerationPanel):
    def __init__(self, bot, owner, *, moderation=True):
        super().__init__(bot, owner)
        self.filter = "all"
        self.moderation = moderation

    async def check(self, i):
        if self.moderation:
            await super().check(i)
        else:
            from .ui import require_organizer

            require_organizer(self.bot, i, user_id=self.user_id)

    async def render(self):
        guild = self.bot.get_guild(self.bot.config.guild_id)
        now = int(time.time())
        rows = await self.bot.db.rows(
            """SELECT user_id,score,strikes,blocked_until FROM reputation"""
        )
        rep = {r["user_id"]: r for r in rows}
        cases = (
            await self.bot.db.rows(
                """SELECT DISTINCT user_id,kind FROM moderation_cases
            WHERE closed IS NULL AND (until IS NULL OR until>?)""",
                (now,),
            )
            if self.moderation
            else []
        )
        flags = {}
        for c in cases:
            flags.setdefault(c["user_id"], set()).add(c["kind"])
        members = {m.id: m.display_name for m in guild.members if not m.bot}
        ids = sorted(set(members) | set(rep) | set(flags))

        def matches(uid):
            state = rep.get(uid, {})
            kinds = flags.get(uid, set())
            return {
                "all": True,
                "watch": "watch" in kinds,
                "violation": "violation" in kinds,
                "penalty": bool(kinds & {"ban", "points", "warning"})
                or (state.get("blocked_until") or 0) > now,
                "positive": state.get("score", 0) > 0,
                "rep": bool(state.get("strikes") or (state.get("score") or 0) < 0),
            }[self.filter]

        ids = [uid for uid in ids if matches(uid)]
        self.page = min(self.page, max(0, (len(ids) - 1) // 10))
        shown = ids[self.page * 10 : self.page * 10 + 10]
        self.clear_items()

        async def filter_by(i, value):
            self.filter, self.page = value, 0
            await replace_view(i, self)

        self.menu(
            "Кого показать",
            [
                discord.SelectOption(label=v, value=k, default=self.filter == k)
                for k, v in (
                    ("all", "Все участники"),
                    ("rep", "Неявки или отрицательный баланс"),
                    ("positive", "Положительный баланс"),
                    ("violation", "Нарушения"),
                    ("penalty", "Действующие наказания"),
                    ("watch", "Под наблюдением"),
                )
                if self.moderation or k in ("all", "rep", "positive")
            ],
            filter_by,
            0,
        )

        async def select(i, value):
            if self.moderation:
                await replace_view(i, CasePanel(self.bot, self.user_id, int(value)))
            else:
                from .players import PlayerView

                member = i.guild.get_member(int(value))
                if not member:
                    raise UserError("Участник покинул сервер.")
                await replace_view(i, PlayerView(self.bot, self.user_id, member))

        if shown:
            self.menu(
                "Открыть участника",
                [
                    discord.SelectOption(label=members.get(n, str(n))[:100], value=str(n))
                    for n in shown
                ],
                select,
                1,
            )
        lookup = discord.ui.UserSelect(placeholder="Найти участника на сервере", row=2)

        async def lookup_member(i):
            await self.check(i)
            member = lookup.values[0]
            if member.bot:
                raise UserError("Выбери участника сервера.")
            await select(i, member.id)

        lookup.callback = lookup_member
        self.add_item(lookup)
        for label, step in (("Назад", -1), ("Далее", 1)):
            if 0 <= (self.page + step) * 10 < len(ids):

                async def flip(i, step=step):
                    self.page += step
                    await replace_view(i, self)

                self.button(label, flip, 3)
        return discord.Embed(
            title="Участники · ADM",
            description="\n".join(
                f"<@{uid}> · баланс {rep.get(uid, {}).get('score', 0):+d}" for uid in shown
            )
            or "Список пуст.",
        )


class CasePanel(ModerationPanel):
    def __init__(self, bot, owner, uid):
        super().__init__(bot, owner)
        self.uid, self.selected = uid, None

    async def render(self):
        rows = await self.bot.db.rows(
            "SELECT * FROM moderation_cases WHERE user_id=? ORDER BY id DESC", (self.uid,)
        )
        self.page = min(self.page, max(0, (len(rows) - 1) // 8))
        shown = rows[self.page * 8 : self.page * 8 + 8]
        case = next((r for r in shown if r["id"] == self.selected), None)
        self.clear_items()
        embed = discord.Embed(title="Модерация участника", description=f"<@{self.uid}>")
        for r in shown:
            state = "действует" if active(r, int(time.time())) else "закрыто"
            embed.add_field(
                name=f"#{r['id']} · {KINDS[r['kind']]} · {state}",
                value=f"{summary(r)} · <@{r['actor_id']}>",
                inline=False,
            )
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
                0,
            )
        operations = [("watch", "Новое наблюдение"), ("violation", "Новое нарушение")]
        if case and active(case, int(time.time())):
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
            await i.response.send_modal(
                CaseForm(self, value, case if value not in ("watch", "violation") else None)
            )

        self.menu(
            "Действие", [discord.SelectOption(label=v, value=k) for k, v in operations], act, 1
        )
        if case:

            async def history(i):
                await replace_view(i, History(self, case))

            self.button("История записи", history, 2)
            if case["kind"] != "watch":

                async def notify(i):
                    view = ConfirmDM(self, case)
                    await i.response.send_message(
                        "Отправить участнику в ЛС?\n" + summary(case),
                        view=view,
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )

                self.button("Уведомить в ЛС", notify, 2)
        for label, step in (("Назад", -1), ("Далее", 1)):
            if 0 <= (self.page + step) * 8 < len(rows):

                async def flip(i, step=step):
                    self.page += step
                    self.selected = None
                    await replace_view(i, self)

                self.button(label, flip, 3)

        async def catalog(i):
            await replace_view(i, PlayerCatalog(self.bot, self.user_id))

        self.button("Каталог участников", catalog, 3)

        async def open_timeline(i):
            await replace_view(i, PlayerHistory(self))

        self.button("Полная история", open_timeline, 3)
        return embed


class PlayerHistory(ModerationPanel):
    def __init__(self, parent):
        super().__init__(parent.bot, parent.user_id)
        self.parent = parent

    async def render(self):
        self.clear_items()
        rows = await self.bot.db.rows(
            """
            SELECT a.id,a.created,a.actor_id,a.reason AS text,a.action,a.event_id,0 AS mod,
                a.delta,a.manual_until FROM reputation_actions a WHERE a.user_id=?
            UNION ALL SELECT h.id,h.created,h.actor_id,h.detail,c.kind||' · '||h.action,
                c.id,1,0,NULL FROM moderation_history h JOIN moderation_cases c ON c.id=h.case_id
            WHERE c.user_id=? ORDER BY created DESC,mod DESC,id DESC LIMIT 4 OFFSET ?
        """,
            (self.parent.uid, self.parent.uid, self.page * 3),
        )
        e = discord.Embed(title="История участника", description=f"<@{self.parent.uid}>")
        for r in rows[:3]:
            author = f"<@{r['actor_id']}>" if r["actor_id"] else "Julian"
            if r["mod"]:
                kind, op = r["action"].split(" · ")
                name = f"{KINDS[kind]} #{r['event_id']} · {ACTIONS[op]}"
            else:
                from .attendance import ATTENDANCE_LABELS

                name = ATTENDANCE_LABELS.get(
                    r["action"],
                    {"balance": "Баланс", "reset": "Ограничение"}.get(r["action"], r["action"]),
                )
                if r["delta"]:
                    name += f" · {r['delta']:+d}"
                if r["event_id"]:
                    name += f" · событие #{r['event_id']}"
            e.add_field(
                name=name,
                value=f"{author} · <t:{r['created']}:f>\n"
                + discord.utils.escape_markdown(r["text"] or "")[:880],
                inline=False,
            )
        notices = [r for r in rows[:3] if not r["mod"] and r["action"] in ("balance", "reset")]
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
            author = f"<@{r['actor_id']}>" if r["actor_id"] else "Julian"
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
    def __init__(self, panel, operation, case):
        super().__init__(title=KINDS.get(operation, ACTIONS.get(operation, "Запись")))
        self.panel, self.operation, self.case = panel, operation, case
        self.reason = discord.ui.TextInput(label="Причина", max_length=400)
        self.add_item(self.reason)
        self.note = discord.ui.TextInput(
            label="Служебная заметка или доказательства",
            required=False,
            max_length=1200,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(self.note)
        self.days = self.points = self.visibility = None
        if operation in ("watch", "ban", "extend", "points", "warning"):
            self.days = discord.ui.TextInput(
                label="Срок в днях", required=operation in ("ban", "extend"), max_length=4
            )
            self.add_item(self.days)
        if operation == "points":
            self.points = discord.ui.TextInput(label="Сколько баллов снять", max_length=5)
            self.add_item(self.points)
        if operation in ("violation", "convert"):
            self.visibility = discord.ui.Select(
                options=[
                    discord.SelectOption(
                        label="Только для модераторов", value="private", default=True
                    ),
                    discord.SelectOption(label="Показывать в репутации", value="public"),
                ]
            )
            self.add_item(discord.ui.Label(text="Видимость нарушения", component=self.visibility))

    async def on_submit(self, i):
        p = self.panel
        await p.check(i)
        try:
            days = int(str(self.days)) if self.days and str(self.days) else None
            points = int(str(self.points)) if self.points else None
        except ValueError as exc:
            raise UserError("Срок и баллы вводятся целым числом.") from exc
        op = self.operation
        await i.response.defer()
        p.selected = await change(
            p.bot.db,
            p.uid,
            p.user_id,
            i.id,
            "create" if op in KINDS else op,
            str(self.reason),
            kind="violation" if op == "convert" else op,
            case_id=self.case["id"] if self.case else None,
            expected=self.case["revision"] if self.case else None,
            days=days,
            amount=points,
            public=bool(self.visibility and self.visibility.values == ["public"]),
            note=str(self.note),
        )
        p.page = 0
        if op in ("ban", "points", "close", "void", "extend"):
            p.bot.roles.requested = True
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
                        f"rep-manual-dm:{self.case['id']}",
                        "moderation_legacy",
                        self.case["id"],
                        self.uid,
                        actor=self.user_id,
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
