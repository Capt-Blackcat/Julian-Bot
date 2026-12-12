"""Reputation settings and entry points for the existing panels."""

import json
from uuid import uuid4

import discord

from .access import require_setup
from .community_ui import CommunityView, Form
from .domain import UserError, clean_entry, fetch_one, record_change
from .reputation import ACCESS, AUTOMATIC, DEFAULT, TRIGGERS, policy, rules
from .select_search import SearchableSelect
from .ui import add_back_button, consume_confirmation, replace_view, require_organizer


async def load_policy(db):
    async with db.lock:
        cfg, row = await policy(db.conn)
    return cfg, dict(row)


async def load_rules(db, trigger=None, *, include_disabled=False):
    async with db.lock:
        return await rules(db.conn, trigger, include_disabled=include_disabled)


def rule_picker(entries, *, optional=False, selected=None, row=None):
    if not entries:
        raise UserError("В настройках Julian нет доступных правил.")
    options = [
        discord.SelectOption(
            label=f"{r['name']} · {r['delta']:+d}"[:100],
            value=r["key"],
            default=r["key"] == selected,
        )
        for r in entries
    ]
    return SearchableSelect(
        placeholder="Выбери правило",
        min_values=0 if optional else 1,
        required=not optional,
        options=options,
        row=row,
    )


class PolicyPanel(CommunityView):
    def __init__(self, parent):
        super().__init__(parent.bot, parent.user_id)
        self.parent, self.selected = parent, None

    async def check(self, i):
        await super().check(i)
        require_setup(self.bot, i)

    async def render(self):
        self.clear_items()
        cfg, revision = await load_policy(self.bot.db)
        embed = discord.Embed(title="⚖️ Репутация · настройки", color=0xA878FF)
        embed.add_field(
            name="Основные показатели",
            value=(
                f"Старт **{cfg['start']}** · шкала {cfg['min']}–{cfg['max']}\n"
                + "\n".join(f"{low}+ · {name} · {ACCESS[mode]}" for low, name, mode in cfg["tiers"])
            ),
            inline=False,
        )
        embed.add_field(
            name="Автоматика",
            value=(
                f"Явка · до {cfg['participation_cap']} за {cfg['participation_days']} дн.\n"
                f"Восстановление · +{cfg['recovery_points']} за {cfg['recovery_days']} дн., "
                f"до {cfg['recovery_ceiling']}\nРоль после события · {cfg['hold_hours']} ч."
            ),
            inline=False,
        )
        embed.add_field(
            name="Уведомления",
            value=(
                f"Сводка не чаще раза за {cfg['notify_hours']} ч. "
                "Для ручной правки ЛС можно подтвердить отдельно."
            ),
            inline=False,
        )
        for label, emoji, section in (
            ("Показатели", "📊", "main"),
            ("Явка и сроки", "🕒", "attendance"),
            ("Восстановление", "🌿", "recovery"),
            ("Уведомления", "✉️", "notices"),
        ):
            button = discord.ui.Button(label=label, emoji=emoji, row=0)

            async def open_form(i, kind=section):
                await self.check(i)
                await i.response.send_modal(PolicyForm(self, cfg, revision["revision"], kind))

            button.callback = open_form
            self.add_item(button)

        async def edit_rules(i):
            await self.check(i)
            await replace_view(i, RulePanel(self))

        button = discord.ui.Button(label="Начисления и штрафы", emoji="📋", row=1)
        button.callback = edit_rules
        self.add_item(button)

        async def reset(i):
            await self.check(i)
            await i.response.send_message(
                "Вернуть настройки по умолчанию? История начислений сохранится.",
                ephemeral=True,
                view=ResetPolicy(self, revision["revision"]),
            )

        button = discord.ui.Button(label="Сбросить настройки", emoji="↩️", row=1)
        button.callback = reset
        self.add_item(button)
        add_back_button(self, self.parent, label="К настройке Julian", row=1)
        return embed


class ResetPolicy(CommunityView):
    def __init__(self, panel, revision):
        super().__init__(panel.bot, panel.user_id)
        self.panel, self.revision = panel, revision

    @discord.ui.button(label="Вернуть значения по умолчанию", style=discord.ButtonStyle.danger)
    async def confirm(self, i, button):
        await self.panel.check(i)
        if await consume_confirmation(self, i):
            await save_policy(self.panel, i, self.revision, {}, reset=True)
            await i.edit_original_response(embed=await self.panel.render(), view=self.panel)


async def save_policy(panel, i, revision, updates, *, reset=False):
    await panel.check(i)
    db = panel.bot.db
    async with db.transaction() as conn:
        old = await fetch_one(
            conn, "SELECT values_json,revision FROM reputation_policy WHERE id=1", ()
        )
        if old["revision"] != revision:
            raise UserError("Настройки изменились. Открой панель заново.")
        values = {} if reset else json.loads(old["values_json"]) | updates
        effective = DEFAULT | values
        if not (
            effective["min"] <= effective["start"] <= effective["max"]
            and effective["min"] <= effective["recovery_ceiling"] <= effective["max"]
            and effective["tiers"][0][0] == effective["min"]
            and effective["tiers"][-1][0] <= effective["max"]
        ):
            raise UserError(
                "Первый порог должен совпадать с минимумом. Остальные числа должны быть в шкале."
            )
        await conn.execute(
            "UPDATE reputation_policy SET values_json=?,revision=revision+1 WHERE id=1",
            (json.dumps(values, ensure_ascii=False),),
        )
        if reset:
            await conn.execute("DELETE FROM reputation_rules")
        await conn.execute("UPDATE reputation SET next_check=unixepoch()")
        await record_change(
            conn,
            i.user.id,
            "settings",
            "reputation.policy",
            "guild",
            i.guild_id,
            {"reset": reset, "values": updates},
        )
    panel.bot.roles.requested = True


class PolicyForm(Form):
    fields = {
        "main": (
            ("min", "Минимум", 0, 100),
            ("max", "Максимум", 1, 100),
            ("start", "Начальный баланс", 0, 100),
        ),
        "attendance": (
            ("participation_cap", "Лимит баллов за явку", 0, 100),
            ("participation_days", "Окно лимита в днях", 1, 90),
            ("absence_days", "Окно неявок в днях", 1, 365),
            ("late_hours", "Когда отказ становится поздним, часы", 0, 168),
            ("hold_hours", "Сколько часов держать роль", 0, 168),
        ),
        "recovery": (
            ("recovery_days", "Период без нарушений, дни", 1, 365),
            ("recovery_points", "Баллы за период, 0 — выкл.", 0, 100),
            ("recovery_ceiling", "До какого баланса восстанавливать", 0, 100),
        ),
        "notices": (("notify_hours", "Интервал сводок в часах", 1, 168),),
    }
    titles = {
        "main": "Основные показатели",
        "attendance": "Явка и сроки",
        "recovery": "Восстановление",
        "notices": "Уведомления",
    }

    def __init__(self, panel, cfg, revision, section):
        super().__init__(title=self.titles[section], timeout=600)
        self.panel, self.revision, self.section = panel, revision, section
        self.numbers = {}
        for key, label, _, _ in self.fields[section]:
            item = discord.ui.TextInput(label=label, default=str(cfg[key]), max_length=4)
            self.numbers[key] = item
            self.add_item(item)
        self.checkboxes = {}
        for key, label in (
            {
                "main": {"manual_admission": "Ручной допуск к отдельному событию"},
                "notices": {
                    "notify_awards": "Ручные награды",
                    "notify_penalties": "Штрафы",
                    "notify_status": "Статусы и ограничения",
                },
            }.get(section, {})
        ).items():
            item = discord.ui.Checkbox(default=cfg[key])
            self.checkboxes[key] = item
            self.add_item(discord.ui.Label(text=label, component=item))
        if section == "main":
            self.tiers = discord.ui.TextInput(
                label="Пороги | Статусы | Допуск",
                style=discord.TextStyle.paragraph,
                max_length=380,
                default="\n".join(f"{n} | {name} | {mode}" for n, name, mode in cfg["tiers"]),
            )
            self.add_item(
                discord.ui.Label(
                    text="Порог, название и режим каждой ступени",
                    component=self.tiers,
                    description="0 | Критическая | closed. Режимы: closed, approval, warn, open.",
                )
            )

    async def on_submit(self, i):
        await self.panel.check(i)
        values = {}
        try:
            for key, _, lo, hi in self.fields[self.section]:
                value = int(str(self.numbers[key]))
                if not lo <= value <= hi:
                    raise ValueError
                values[key] = value
            if self.section == "main":
                tiers = []
                for line in str(self.tiers).splitlines():
                    low, name, mode = (v.strip() for v in line.split("|"))
                    if mode not in ACCESS or not 1 <= len(name) <= 40:
                        raise ValueError
                    tiers.append([int(low), name, mode])
                levels = [row[0] for row in tiers]
                if not tiers or len(tiers) > 5 or sorted(set(levels)) != levels:
                    raise ValueError
                values["tiers"] = tiers
        except ValueError as exc:
            raise UserError(
                "Проверь числа и формат порогов. Пороги должны строго возрастать."
            ) from exc
        values.update({key: item.value for key, item in self.checkboxes.items()})
        await i.response.defer()
        await save_policy(self.panel, i, self.revision, values)
        await self.panel.redraw(i)


class RulePanel(CommunityView):
    def __init__(self, parent):
        super().__init__(parent.bot, parent.user_id)
        self.parent = parent
        self.selected = None

    async def check(self, i):
        await self.parent.check(i)

    async def render(self):
        self.clear_items()
        available = await load_rules(self.bot.db, include_disabled=True)
        selected = next((r for r in available if r["key"] == self.selected), None)
        embed = discord.Embed(
            title="📋 Начисления и штрафы",
            color=0xA878FF,
            description="Выбери правило. Новые начисления используют текущую редакцию.",
        )
        if available:
            pick = rule_picker(available, selected=self.selected, row=0)

            async def choose(i):
                await self.check(i)
                self.selected = pick.values[0]
                await replace_view(i, self)

            pick.callback = choose
            self.add_item(pick)
        if selected:
            embed.add_field(
                name=selected["name"],
                value=(
                    f"{TRIGGERS[selected['trigger']]} · {selected['delta']:+d} · "
                    + ("Включено" if selected["enabled"] else "Отключено")
                ),
            )
        entries = [("Добавить", "➕", None)]
        if selected:
            entries.append(("Изменить", "✏️", selected))
        for label, emoji, rule in entries:
            button = discord.ui.Button(label=label, emoji=emoji, row=1)

            async def open_form(i, original=rule):
                await self.check(i)
                _, revision = await load_policy(self.bot.db)
                await i.response.send_modal(RuleForm(self, original, revision["revision"]))

            button.callback = open_form
            self.add_item(button)
        if selected:
            for label, emoji, active in (
                (
                    "Отключить" if selected["enabled"] else "Включить",
                    "🔌",
                    int(not selected["enabled"]),
                ),
                ("Удалить", "🗑️", -1),
            ):
                button = discord.ui.Button(label=label, emoji=emoji, row=1)

                async def toggle(i, state=active):
                    await self.check(i)
                    await i.response.defer()
                    await save_rule(self, i, selected | {"enabled": state}, selected)
                    await self.redraw(i)

                button.callback = toggle
                self.add_item(button)
        add_back_button(self, self.parent, label="К репутации", row=1)
        return embed


class RuleForm(Form, title="Правило репутации"):
    def __init__(self, panel, rule, revision):
        super().__init__(timeout=600)
        self.panel, self.original, self.revision = panel, rule, revision
        rule = rule or {}
        self.name = discord.ui.TextInput(label="Название", max_length=60, default=rule.get("name"))
        self.points = discord.ui.TextInput(
            label="Баллы со знаком", max_length=4, default=str(rule.get("delta", 0))
        )
        self.kind = discord.ui.Select(
            options=[
                discord.SelectOption(label=name, value=key, default=key == rule.get("trigger"))
                for key, name in TRIGGERS.items()
            ]
        )
        self.add_item(self.name)
        self.add_item(self.points)
        self.add_item(discord.ui.Label(text="Когда применяется", component=self.kind))

    async def on_submit(self, i):
        await self.panel.check(i)
        try:
            delta = int(str(self.points))
            if not -100 <= delta <= 100:
                raise ValueError
        except ValueError as exc:
            raise UserError("Баллы задаются целым числом от −100 до +100.") from exc
        kind = self.kind.values[0]
        if (
            kind in ("present", "community", "distinction")
            and delta < 0
            or kind in ("late", "timely", "violation", "absent_1", "absent_2", "absent_3")
            and delta > 0
        ):
            raise UserError("Для выбранного триггера проверь знак баллов.")
        rule = dict(
            key=self.original["key"] if self.original else uuid4().hex,
            name=clean_entry(str(self.name), 60, "Название"),
            trigger=kind,
            delta=delta,
            enabled=self.original["enabled"] if self.original else 1,
        )
        await i.response.defer()
        await save_rule(self.panel, i, rule, self.original, policy_revision=self.revision)
        self.panel.selected = rule["key"]
        await self.panel.redraw(i)


async def save_rule(panel, i, rule, expected, *, policy_revision=None):
    await panel.check(i)
    async with panel.bot.db.transaction() as conn:
        cfg, revision = await policy(conn)
        if policy_revision is not None and revision["revision"] != policy_revision:
            raise UserError("Настройки изменились. Открой форму заново.")
        entries = await rules(conn, include_disabled=True)
        current = next((r for r in entries if r["key"] == rule["key"]), None)
        if current != expected:
            raise UserError("Правило изменилось. Открой карточку заново.")
        if (
            rule["enabled"] == 1
            and rule["trigger"] in AUTOMATIC
            and any(
                r["key"] != rule["key"] and r["enabled"] == 1 and r["trigger"] == rule["trigger"]
                for r in entries
            )
        ):
            raise UserError(
                "Для автоматического триггера действует одно правило. Сначала отключи прежнее."
            )
        await conn.execute(
            """INSERT INTO reputation_rules(key,name,trigger,delta,enabled,revision)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET name=excluded.name,trigger=excluded.trigger,
               delta=excluded.delta,enabled=excluded.enabled,revision=excluded.revision""",
            (rule["key"], rule["name"], rule["trigger"], rule["delta"], rule["enabled"], i.id),
        )
        await record_change(
            conn, i.user.id, "settings", "reputation.rule", "guild", i.guild_id, rule
        )


class AdmissionForm(Form, title="Допуск к событию"):
    def __init__(self, parent):
        super().__init__(timeout=300)
        self.parent = parent
        self.user = discord.ui.UserSelect(placeholder="Выбери участника")
        self.action = discord.ui.Select(
            options=[
                discord.SelectOption(label="Одобрить участие", value="yes"),
                discord.SelectOption(label="Отозвать одобрение", value="no"),
            ]
        )
        self.add_item(discord.ui.Label(text="Участник", component=self.user))
        self.add_item(discord.ui.Label(text="Действие", component=self.action))

    async def on_submit(self, i):
        from .reputation import event_access, set_admission

        p = self.parent
        require_organizer(p.bot, i, user_id=p.user_id)
        member = self.user.values[0]
        if member.bot:
            raise UserError("Выбери участника сервера.")
        await i.response.defer(ephemeral=True, thinking=True)
        allowed = self.action.values[0] == "yes"
        await set_admission(p.bot.db, p.event_id, member.id, p.user_id, allowed)
        p.bot.roles.requested = True
        mode = await event_access(p.bot.db, member.id, p.event_id)
        text = "Одобрение записано." if allowed else "Одобрение отозвано."
        if mode == "sanction":
            text += " Действующее глобальное ограничение остаётся в силе."
        await i.followup.send(text, ephemeral=True)


class FinishAwards(Form, title="Награды за участие"):
    def __init__(self, parent, entries):
        super().__init__(timeout=300)
        self.parent = parent
        self.choice = rule_picker(entries)
        self.users = discord.ui.UserSelect(max_values=25, placeholder="От одного до 25 участников")
        self.reason = discord.ui.TextInput(label="За что награждаем", max_length=240)
        self.add_item(discord.ui.Label(text="Степень участия", component=self.choice))
        self.add_item(discord.ui.Label(text="Участники", component=self.users))
        self.add_item(self.reason)

    async def search_access(self, i):
        await self.parent.check(i)

    async def on_submit(self, i):
        p = self.parent
        await p.check(i)
        ids = {m.id for m in self.users.values if not m.bot}
        eligible = (set(p.candidates) - p.absent - p.excused) | p.additional
        if not ids or not ids <= eligible:
            raise UserError("Выбери только пришедших из текущей ведомости.")
        reason = clean_entry(str(self.reason), 240, "Причина")
        await i.response.defer()
        for uid in ids:
            p.bonuses[uid] = (self.choice.values[0], reason)
        await p.redraw(i)


class PersonalReputation(CommunityView):
    def __init__(self, bot, uid, *, parent=None):
        super().__init__(bot, uid)
        self.parent = parent

    async def render(self):
        from .attendance import ATTENDANCE_LABELS, reputation_text

        self.clear_items()
        state = await self.bot.roles.attendance.reputation(self.user_id)
        cfg, _ = await load_policy(self.bot.db)
        tracking = (
            f"+{cfg['recovery_points']} за {cfg['recovery_days']} дн. без нарушений, "
            f"до {cfg['recovery_ceiling']}. Активные санкции ставят восстановление на паузу."
        )
        rows = await self.bot.db.rows(
            """SELECT created,action,rule_name,delta,event_id,voided_at FROM reputation_actions
               WHERE user_id=? AND (source_key IS NULL OR source_key NOT LIKE 'case:%'
                   AND source_key NOT LIKE 'case-points:%' OR EXISTS (
                     SELECT 1 FROM moderation_cases c WHERE c.user_id=reputation_actions.user_id
                     AND source_key='case:'||c.id AND c.public=1
                   ))
               ORDER BY created DESC,id DESC LIMIT 7 OFFSET ?""",
            (self.user_id, self.page * 6),
        )
        embed = discord.Embed(
            title="⚖️ Моя репутация", description=reputation_text(state), color=0xA878FF
        )
        embed.add_field(name="Восстановление", value=tracking, inline=False)
        for row in rows[:6]:
            title = row["rule_name"] or ATTENDANCE_LABELS.get(row["action"], "Запись репутации")
            if row["delta"] is not None:
                title += f" · {row['delta']:+d}"
            suffix = " · отменено" if row["voided_at"] else ""
            if row["event_id"]:
                suffix += f" · событие #{row['event_id']}"
            embed.add_field(
                name=title[:256], value=f"<t:{row['created']}:f>" + suffix, inline=False
            )
        for label, step, enabled in (("⬅️", -1, self.page > 0), ("➡️", 1, len(rows) > 6)):
            if enabled:
                button = discord.ui.Button(label=label, row=0)

                async def flip(i, delta=step):
                    await self.check(i)
                    self.page += delta
                    await replace_view(i, self)

                button.callback = flip
                self.add_item(button)
        if self.parent is not None:
            add_back_button(self, self.parent, label="К моим задачам", row=0)
        return embed


class VoidAward(Form, title="Отменить начисление"):
    def __init__(self, parent, entry):
        super().__init__(timeout=300)
        self.parent, self.entry = parent, entry
        self.notify = discord.ui.Checkbox(default=False)
        self.add_item(discord.ui.Label(text="Уведомить в ЛС", component=self.notify))
        self.reason = discord.ui.TextInput(label="Причина отмены", max_length=240)
        self.add_item(self.reason)

    async def on_submit(self, i):
        from .reputation import void_entry

        await self.parent.check(i)
        await i.response.defer()
        await void_entry(
            self.parent.bot.db,
            self.parent.uid,
            self.entry,
            self.parent.user_id,
            str(self.reason),
            notify=self.notify.value,
        )
        self.parent.bot.roles.requested = True
        await self.parent.redraw(i)
