"""One catalog for attendance-derived awards and explicit grants."""

import discord

from .community_ui import CommunityView, Form, require_staff
from .domain import UserError, clean_entry, fetch_one, record_change
from .profiles import ACHIEVEMENT_LIMIT, checked_emoji
from .ui import escaped, replace_view


async def event_grants(db, award, users, actor, grant, reason):
    if award >= 0 or not 1 <= len(users) <= 25:
        raise UserError("Выбери награду события и до 25 участников.")
    async with db.transaction() as conn:
        if not await fetch_one(
            conn,
            "SELECT 1 FROM award_catalog WHERE id=? AND (archived=0 OR ?=0)",
            (award, int(grant)),
        ):
            raise UserError("Награда недоступна.")
        changed = 0
        for uid in set(users):
            current = await fetch_one(
                conn, "SELECT 1 FROM event_awards WHERE event_id=? AND user_id=?", (-award, uid)
            )
            if bool(current) == grant:
                continue
            await conn.execute(
                """INSERT INTO event_award_overrides VALUES(?,?,?,unixepoch(),?)
                ON CONFLICT(event_id,user_id) DO UPDATE SET granted=excluded.granted,
                changed=excluded.changed,actor=excluded.actor""",
                (-award, uid, int(grant), actor),
            )
            await record_change(
                conn,
                actor,
                "assign",
                "achievement.grant" if grant else "achievement.revoke",
                "member",
                uid,
                {"achievement_id": award, "reason": reason},
            )
            changed += 1
        return changed


class Awards(CommunityView):
    def __init__(self, bot, user_id, *, admin=False, parent=None):
        super().__init__(bot, user_id, organizer=admin)
        self.admin, self.parent = admin, parent
        self.uid = user_id
        self.mode = "all" if parent else "owned"
        self.query = ""
        self.selected = None
        self.receivers = False
        self.notice = ""

    async def manage(self, i):
        await self.check(i)
        if not self.admin:
            raise UserError("Только для организаторов.")
        await require_staff(self.bot, i)

    def button(self, label, callback, row=3):
        item = discord.ui.Button(label=label, row=row)

        async def click(i):
            await self.check(i)
            await callback(i)

        item.callback = click
        self.add_item(item)

    async def render(self):
        self.clear_items()
        db = self.bot.db
        modes = {
            "owned": "Полученные",
            "all": "Все ачивки",
            "event": "🎟 За события",
            "manual": "🏅 Ручные",
            "stars": "⭐ Звёзды",
        }
        if self.admin:
            modes["archive"] = "Архив"
        menu = discord.ui.Select(
            row=0,
            options=[
                discord.SelectOption(label=v, value=k, default=self.mode == k)
                for k, v in modes.items()
            ],
        )

        async def mode(i):
            self.mode = menu.values[0]
            self.query = ""
            self.page = 0
            self.receivers = False
            await replace_view(i, self)

        menu.callback = mode
        self.add_item(menu)
        embed = discord.Embed(
            title="🏆 Ачивки и звёзды",
            description=f"<@{self.uid}> · {modes[self.mode]}"
            + (f" · {escaped(self.query)}" if self.query else ""),
            color=0xE2B442,
        )
        if self.notice:
            embed.description += "\n" + self.notice
            self.notice = ""
        if self.admin:
            lookup = discord.ui.UserSelect(placeholder="Найти участника", row=1)

            async def switch(i):
                await self.manage(i)
                if lookup.values[0].bot:
                    raise UserError("Выбери участника.")
                self.uid = lookup.values[0].id
                self.page, self.mode, self.query, self.receivers = 0, "owned", "", False
                await replace_view(i, self)

            lookup.callback = switch
            self.add_item(lookup)
        stars = self.mode == "stars"
        if stars:
            rows = await db.rows(
                "SELECT author_id,message,day FROM kudos WHERE user_id=? ORDER BY created DESC",
                (self.uid,),
            )
        elif self.receivers and self.admin:
            rows = await db.rows(
                "SELECT user_id,granted_at FROM earned_awards WHERE id=? ORDER BY "
                "granted_at DESC,user_id",
                (self.selected,),
            )
            award = await db.one("SELECT name FROM award_catalog WHERE id=?", (self.selected,))
            embed.description = "Получатели · " + escaped(award["name"] if award else "—")
        else:
            criteria = {
                "all": "c.archived=0",
                "owned": "g.user_id IS NOT NULL",
                "event": "c.archived=0 AND c.id<0",
                "manual": "c.archived=0 AND c.id>0",
                "archive": "c.archived=1",
            }
            rows = await db.rows(
                f"""SELECT c.*,g.granted_at FROM award_catalog c LEFT JOIN earned_awards g
                ON c.id=g.id AND g.user_id=? WHERE {criteria[self.mode]}
                ORDER BY g.granted_at DESC,c.name,c.id""",
                (self.uid,),
            )
        if self.query and not self.receivers:
            rows = [
                r
                for r in rows
                if self.query.casefold() in " ".join(str(v) for v in r.values()).casefold()
            ]
        pages = max(1, (len(rows) + 4) // 5)
        self.page = min(self.page, pages - 1)
        shown = rows[5 * self.page : 5 * self.page + 5]
        for r in shown:
            if stars:
                name, value = (
                    f"⭐ {r['day']} · от <@{r['author_id']}>",
                    escaped(r["message"]) or "⭐",
                )
            elif self.receivers:
                name, value = "Получатель", f"<@{r['user_id']}> · <t:{r['granted_at']}:D>"
            else:
                name = f"{r['emoji']} {escaped(r['name'])}"
                source = (
                    "Событие · " + escaped(r["event_title"]) if r["id"] < 0 else "Ручная выдача"
                )
                when = f"<t:{r['granted_at']}:D>" if r["granted_at"] else "Не получена"
                value = f"{source} · {when}\n" + escaped(
                    r["description"] or ("За участие" if r["id"] < 0 else "Награда сообщества")
                )
            embed.add_field(name=name[:256], value=value[:850], inline=False)
        if not shown:
            embed.description += "\nНет записей. Выбери другой фильтр."
        embed.set_footer(text=f"{self.page + 1}/{pages} · всего {len(rows)}")
        for label, step in (("←", -1), ("→", 1)):
            if 0 <= self.page + step < pages:

                async def flip(i, d=step):
                    self.page += d
                    await replace_view(i, self)

                self.button(label, flip, 4)
        if self.receivers:

            async def back(i):
                self.receivers = False
                self.page = self.previous_page
                await replace_view(i, self)

            self.button("К наградам", back, 4)
            return embed

        async def search(i):
            await i.response.send_modal(AwardSearch(self))

        self.button("🔎 Поиск", search, 4)
        if self.parent:

            async def home(i):
                await replace_view(i, self.parent)

            self.button("Назад", home, 4)
        if self.admin and not stars:

            async def create(i):
                await i.response.send_modal(AwardForm(self))

            self.button("➕ Создать", create, 4)
            if shown:
                chosen = next((r for r in shown if r["id"] == self.selected), shown[0])
                self.selected = chosen["id"]
                select = discord.ui.Select(
                    row=2,
                    options=[
                        discord.SelectOption(
                            label=r["name"][:100],
                            value=str(r["id"]),
                            default=r == chosen,
                            description=f"#{abs(r['id'])} · "
                            + ("Событие" if r["id"] < 0 else "Ручная"),
                        )
                        for r in shown
                    ],
                )

                async def pick(i):
                    self.selected = int(select.values[0])
                    await replace_view(i, self)

                select.callback = pick
                self.add_item(select)

                async def holders(i):
                    self.receivers = True
                    self.previous_page, self.page = self.page, 0
                    await replace_view(i, self)

                self.button("Получатели", holders)

                async def revoke(i):
                    await i.response.send_modal(AwardPeople(self, chosen, False))

                self.button("➖ Снять", revoke)
                if not chosen["archived"]:

                    async def grant(i):
                        await i.response.send_modal(AwardPeople(self, chosen, True))

                    async def edit(i):
                        await i.response.send_modal(AwardForm(self, chosen))

                    self.button("🏅 Выдать", grant)
                    self.button("✏️ Править", edit)
        return embed


class AwardSearch(Form, title="Найти в текущем разделе"):
    def __init__(self, panel):
        super().__init__(timeout=300)
        self.panel = panel
        self.query = discord.ui.TextInput(
            label="Название или текст · пусто для сброса",
            default=panel.query,
            required=False,
            max_length=100,
        )
        self.add_item(self.query)

    async def on_submit(self, i):
        await self.panel.check(i)
        self.panel.query = str(self.query).strip()
        self.panel.page = 0
        await replace_view(i, self.panel)


class AwardForm(Form):
    def __init__(self, panel, row=None):
        super().__init__(title="Изменить ачивку" if row else "Создать ачивку", timeout=300)
        self.panel, self.row = panel, row
        row = row or {}
        self.name = discord.ui.TextInput(
            label="Название",
            default=row.get("name"),
            max_length=100 if row.get("id", 0) < 0 else ACHIEVEMENT_LIMIT,
        )
        self.icon = discord.ui.TextInput(
            label="Эмодзи", default=row.get("emoji", "🏅"), max_length=256
        )
        self.description = discord.ui.TextInput(
            label="Описание", default=row.get("description"), required=False, max_length=300
        )
        for field in (self.name, self.icon, self.description):
            self.add_item(field)
        self.archive = discord.ui.Checkbox(default=False)
        if row:
            self.add_item(
                discord.ui.Label(
                    text="Архивировать, сохранив полученные награды", component=self.archive
                )
            )

    async def on_submit(self, i):
        p = self.panel
        await p.manage(i)
        await i.response.defer()
        icon = await checked_emoji(str(self.icon), i.guild, p.bot)
        aid = self.row["id"] if self.row else None
        name = clean_entry(str(self.name), self.name.max_length, "Название")
        description = str(self.description).strip()
        archived = bool(self.row and self.archive.value)
        if aid and aid < 0:
            async with p.bot.db.transaction() as conn:
                if not await fetch_one(
                    conn, "SELECT 1 FROM award_catalog WHERE id=? AND archived=0", (aid,)
                ):
                    raise UserError("Награда недоступна.")
                await conn.execute(
                    "INSERT OR REPLACE INTO award_details VALUES(?,?,?,?,?)",
                    (aid, name, icon, description, int(archived)),
                )
                await record_change(
                    conn,
                    p.user_id,
                    "edit",
                    "achievement.edit",
                    "achievement",
                    aid,
                    {"name": name, "archive": archived},
                )
        else:
            aid = await p.bot.community.profiles.achievement(
                name,
                icon,
                p.user_id,
                achievement_id=aid,
                archived=archived,
                description=description,
            )
        p.mode, p.query, p.selected, p.page, p.receivers = (
            "archive" if archived else "all",
            "",
            aid,
            0,
            False,
        )
        p.page = (
            await p.bot.db.one(
                """SELECT n FROM (SELECT c.id,row_number() OVER(
                  ORDER BY g.granted_at DESC,c.name,c.id)-1 AS n
                  FROM award_catalog c LEFT JOIN earned_awards g ON g.id=c.id AND g.user_id=?
                  WHERE c.archived=?) WHERE id=?""",
                (p.uid, int(archived), aid),
            )
        )["n"] // 5
        await p.redraw(i)


class AwardPeople(Form):
    def __init__(self, panel, row, grant):
        super().__init__(
            title=("Выдать · " if grant else "Снять · ") + row["name"][:32], timeout=300
        )
        self.panel, self.row, self.grant = panel, row, grant
        self.users = discord.ui.UserSelect(
            max_values=25 if grant else 1,
            default_values=[discord.Object(id=panel.uid, type=discord.User)]
            if panel.uid != panel.user_id or panel.mode == "owned" and not grant
            else [],
        )
        self.add_item(discord.ui.Label(text="Участники", component=self.users))
        self.reason = discord.ui.TextInput(label="Причина снятия", max_length=240)
        if not grant:
            self.add_item(self.reason)

    async def on_submit(self, i):
        p = self.panel
        await p.manage(i)
        await i.response.defer()
        users = {m.id for m in self.users.values if not m.bot}
        if not users:
            raise UserError("Выбери участника.")
        aid = self.row["id"]
        reason = "Ручная выдача" if self.grant else clean_entry(str(self.reason), 240, "Причина")
        if aid < 0:
            count = await event_grants(p.bot.db, aid, users, p.user_id, self.grant, reason)
        elif self.grant:
            count = await p.bot.community.profiles.grant_many(
                self.row["name"], users, p.user_id, achievement_id=aid
            )
        else:
            await p.bot.community.profiles.revoke_achievement(
                aid, next(iter(users)), p.user_id, reason
            )
            count = 1
        p.notice = f"Изменено наград · {count}"
        p.receivers = False
        await p.redraw(i)
