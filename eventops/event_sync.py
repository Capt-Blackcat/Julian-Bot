"""Persist Discord edits and let organizers approve a single announcement."""

import json
import re

import discord

from .access import staff, staff_channel, verified_member
from .community_db import enqueue
from .domain import UserError, fetch_one, record_change
from .notifications import destination
from .reputation import admission_mode, policy
from .ui import error_reply, escaped

FIELDS = {
    "title": "Название",
    "description": "Описание",
    "starts": "Начало",
    "ends": "Окончание",
    "native_channel_id": "Канал",
    "native_location": "Место",
    "native_cover": "Обложка",
}
MENTIONS = discord.AllowedMentions.none()


async def save_notice(conn, event_id, native_id, changes):
    previous = await fetch_one(
        conn,
        "SELECT id,native_id,changes FROM event_sync_notices WHERE event_id=? AND status='pending'",
        (event_id,),
    )
    if previous:
        if previous["native_id"] == native_id:
            merged = json.loads(previous["changes"])
            for key, pair in changes.items():
                merged[key] = {"was": merged.get(key, pair)["was"], "now": pair["now"]}
            changes = {key: pair for key, pair in merged.items() if pair["was"] != pair["now"]}
        await conn.execute(
            "UPDATE event_sync_notices SET status='superseded' WHERE id=?", (previous["id"],)
        )
    if not changes:
        return
    cur = await conn.execute(
        "INSERT INTO event_sync_notices(event_id,native_id,changes) VALUES(?,?,?)",
        (event_id, native_id, json.dumps(changes, ensure_ascii=False)),
    )
    await enqueue(conn, f"discord-edit-panel:{cur.lastrowid}", "discord_edit_panel", cur.lastrowid)


def value_text(key, value):
    if value is None or value == "":
        return "—"
    if key in ("starts", "ends"):
        return f"<t:{value}:F>"
    if key == "native_channel_id":
        return f"<#{value}>"
    if key == "native_cover":
        return f"[Открыть]({value})"
    return escaped(str(value))


def diff_embed(row, *, public=False):
    title = "Обновление события" if public else "Событие изменилось в Discord"
    embed = discord.Embed(
        title=title,
        color=0xA878FF,
        url=f"https://discord.com/events/{row['guild_id']}/{row['native_id']}",
        description=f"#{row['event_id']} · **{escaped(row['title'])}**",
    )
    if not public:
        embed.description += "\nИзменения сохранены. Оповестить участников?"
    for key, pair in json.loads(row["changes"]).items():
        old, new = (value_text(key, pair[part]) for part in ("was", "now"))
        embed.add_field(
            name=FIELDS[key],
            value=f"**Было**\n{old[:360]}\n**Стало**\n{new[:360]}",
            inline=False,
        )
    return embed


async def latest(db, event_id):
    return await db.one(
        """SELECT n.*,e.title,i.guild_id FROM event_sync_notices n
           JOIN events e ON e.id=n.event_id JOIN instance i ON i.id=1
           WHERE n.event_id=? AND n.native_id=e.discord_id AND n.status='pending'
           AND e.archived=0 AND e.state NOT IN ('done','canceled')
           ORDER BY n.id DESC LIMIT 1""",
        (event_id,),
    )


async def authorize(bot, interaction):
    guild = bot.get_guild(bot.config.guild_id)
    if guild is None or interaction.guild_id not in (None, guild.id):
        raise UserError("Открой плашку на настроенном сервере Julian.")
    member = await verified_member(guild, interaction.user.id)
    if not member or not staff(guild, member, bot.config.organizer_role_id):
        raise UserError("Нужна роль организатора.")
    return guild, member


async def decide(bot, notice_id, guild, member, send):
    if not staff(guild, member, bot.config.organizer_role_id):
        raise UserError("Нужна роль организатора.")
    async with bot.db.transaction() as conn:
        row = await fetch_one(
            conn,
            """SELECT n.*,e.title,e.discord_id,e.state,e.archived FROM event_sync_notices n
                     JOIN events e ON e.id=n.event_id WHERE n.id=?""",
            (notice_id,),
        )
        if (
            not row
            or row["status"] != "pending"
            or row["archived"]
            or row["discord_id"] != row["native_id"]
            or row["state"] in ("done", "canceled")
        ):
            raise UserError("Эта плашка уже закрыта. Открой актуальную карточку события.")
        if send:
            post = await fetch_one(
                conn,
                """SELECT channel_id FROM event_announcements WHERE native_id=?
                         UNION ALL SELECT channel_id FROM announcement_defaults
                         WHERE id=1 LIMIT 1""",
                (row["native_id"],),
            )
            if not post:
                raise UserError("Выбери канал анонсов в настройках Julian.")
            channel, _ = destination(guild, post["channel_id"], actor=member)
            if not channel.permissions_for(guild.me).embed_links:
                raise UserError("Для публикации изменений Julian нужны права встраивать ссылки.")
            cfg, _ = await policy(conn)
            now = int(discord.utils.utcnow().timestamp())
            users = [
                person["user_id"]
                for person in await conn.execute_fetchall(
                    "SELECT user_id FROM interests WHERE event_id=? ORDER BY user_id",
                    (row["native_id"],),
                )
                if await admission_mode(conn, person["user_id"], row["event_id"], now, cfg)
                in ("open", "warn")
            ]
            for start in range(0, max(len(users), 1), 50):
                await enqueue(
                    conn,
                    f"discord-edit-post:{notice_id}:{start}",
                    "discord_edit_post",
                    notice_id,
                    channel=channel.id,
                    users=users[start : start + 50],
                )
        await conn.execute(
            "UPDATE event_sync_notices SET status=?,decided_by=? WHERE id=? AND status='pending'",
            ("publish" if send else "silent", member.id, notice_id),
        )
        await record_change(
            conn,
            member.id,
            "publish",
            "discord.update_notice",
            "event",
            row["event_id"],
            {"notice": notice_id, "announced": send},
        )


class EventSyncButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"julian:event-edit:(?P<notice>[0-9]+):(?P<answer>yes|no)",
):
    def __init__(self, notice, answer):
        super().__init__(
            discord.ui.Button(
                label="Да" if answer == "yes" else "Нет",
                style=discord.ButtonStyle.primary
                if answer == "yes"
                else discord.ButtonStyle.secondary,
                custom_id=f"julian:event-edit:{notice}:{answer}",
            )
        )
        self.notice, self.answer = notice, answer

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["notice"]), match["answer"])

    async def callback(self, interaction):
        try:
            bot = interaction.client
            await interaction.response.defer()
            guild, member = await authorize(bot, interaction)
            await decide(bot, self.notice, guild, member, self.answer == "yes")
            outcome = (
                "Оповещение поставлено в очередь."
                if self.answer == "yes"
                else "Изменения сохранены без оповещения."
            )
            await interaction.edit_original_response(content=outcome, view=None)
        except UserError as exc:
            await error_reply(interaction, exc)


def controls(notice_id):
    view = discord.ui.View(timeout=None)
    for answer in ("yes", "no"):
        view.add_item(EventSyncButton(notice_id, answer))
    return view


async def deliver(bot, guild, job, data):
    row = await bot.db.one(
        """SELECT n.*,e.title,e.state,e.discord_id,e.owner_id,e.creator_id,e.archived,i.guild_id,
                  i.journal_channel FROM event_sync_notices n JOIN events e ON e.id=n.event_id
           JOIN instance i ON i.id=1 WHERE n.id=?""",
        (job["subject_id"],),
    )
    if not row or row["discord_id"] != row["native_id"] or row["archived"]:
        return "skipped"
    if row["state"] in ("done", "canceled"):
        return "skipped"
    if job["kind"] == "discord_edit_post":
        if row["status"] != "publish":
            return "skipped"
        try:
            ch, _ = destination(guild, data["channel"])
        except UserError:
            return "blocked"
        if not ch.permissions_for(guild.me).embed_links:
            return "blocked"
        async with bot.db.lock:
            cfg, _ = await policy(bot.db.conn)
            live = set(
                person["user_id"]
                for person in await bot.db.conn.execute_fetchall(
                    "SELECT user_id FROM interests WHERE event_id=?", (row["native_id"],)
                )
            )
            now = int(discord.utils.utcnow().timestamp())
            users = [
                uid
                for uid in data["users"]
                if uid in live
                and await admission_mode(bot.db.conn, uid, row["event_id"], now, cfg)
                in ("open", "warn")
            ]
        await ch.send(
            " ".join(f"<@{uid}>" for uid in users) or None,
            embed=diff_embed(row, public=True),
            allowed_mentions=discord.AllowedMentions(
                users=[discord.Object(id=uid) for uid in users],
                roles=False,
                everyone=False,
            ),
        )
        return "sent"
    if row["status"] != "pending":
        return "skipped"
    ch = guild.get_channel(row["journal_channel"]) if row["journal_channel"] else None
    if staff_channel(guild, ch):
        permissions = ch.permissions_for(guild.me)
        if permissions.send_messages and permissions.embed_links:
            await ch.send(
                embed=diff_embed(row), view=controls(row["id"]), allowed_mentions=MENTIONS
            )
            return "sent"
    configured = bot.config.organizer_role_id
    role = guild.get_role(configured) if configured else None
    candidates = [row["creator_id"], row["owner_id"], guild.owner_id]
    if role:
        candidates.extend(member.id for member in role.members if not member.bot)
    for uid in dict.fromkeys(uid for uid in candidates if uid):
        member = await verified_member(guild, uid)
        if not member or not staff(guild, member, configured):
            continue
        try:
            await member.send(
                embed=diff_embed(row), view=controls(row["id"]), allowed_mentions=MENTIONS
            )
        except discord.Forbidden:
            continue
        return "sent"
    return "blocked"
