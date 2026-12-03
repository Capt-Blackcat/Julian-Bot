"""Faction membership and durable Discord role synchronization."""

import logging
import re
import time
from uuid import uuid4

import discord

from .domain import UserError, clean_entry, fetch_one, group_key, record_change

log = logging.getLogger(__name__)
RANKS = {
    "owner": "Основатель",
    "leader": "Руководство",
    "recruit": "Приём участников",
    "remove": "Исключение участников",
    "member": "Участник",
}


def parse_color(value):
    raw = value.strip()
    if re.fullmatch(r"#[a-fA-F0-9]{6}", raw):
        return int(raw[1:], 16)
    if re.fullmatch(r"[0-9]{1,8}", raw) and int(raw) <= 0xFFFFFF:
        return int(raw)
    raise UserError("Введите цвет в формате #3366CC или число от 0 до 16777215.")


async def queue(conn, fid, uid=0):
    await conn.execute(
        "INSERT INTO faction_sync(faction_id,user_id) VALUES(?,?) "
        "ON CONFLICT(faction_id,user_id) DO UPDATE SET revision=revision+1,retry_at=0",
        (fid, uid),
    )


async def create(db, actor, name, color):
    name = clean_entry(name, 60, "Фракция")
    color = parse_color(color)
    async with db.transaction() as conn:
        if await fetch_one(
            conn, "SELECT 1 FROM faction_members WHERE user_id=? AND rank='owner'", (actor,)
        ):
            raise UserError("Вы уже возглавляете фракцию.")
        if await fetch_one(conn, "SELECT 1 FROM factions WHERE name_key=?", (group_key(name),)):
            raise UserError("Это название фракции занято.")
        cur = await conn.execute(
            "INSERT INTO factions(name,name_key,color,marker) VALUES(?,?,?,?)",
            (name, group_key(name), color, "Julian-" + uuid4().hex),
        )
        fid = cur.lastrowid
        await conn.execute("INSERT INTO faction_members VALUES(?,?,'owner')", (fid, actor))
        await queue(conn, fid)
        await queue(conn, fid, actor)
        await record_change(conn, actor, "create", "faction.create", "faction", fid, {"name": name})
        return fid


async def change(db, fid, actor, action, target=None, value=None):
    target = actor if target is None else target
    async with db.transaction() as conn:

        async def rank(uid):
            row = await fetch_one(
                conn,
                "SELECT rank FROM faction_members WHERE faction_id=? AND user_id=?",
                (fid, uid),
            )
            return row["rank"] if row else None

        current = await rank(actor)
        other = await rank(target)
        if action in ("accept", "decline"):
            invite = await fetch_one(
                conn,
                "SELECT inviter FROM faction_invites WHERE faction_id=? AND user_id=?",
                (fid, actor),
            )
            if not invite or target != actor:
                raise UserError("Приглашение недоступно.")
            if action == "accept":
                if await rank(invite["inviter"]) not in ("owner", "leader", "recruit"):
                    raise UserError("Пригласивший больше не может принимать участников.")
                await conn.execute(
                    "INSERT OR IGNORE INTO faction_members VALUES(?,?,'member')", (fid, actor)
                )
                await queue(conn, fid, actor)
            await conn.execute(
                "DELETE FROM faction_invites WHERE faction_id=? AND user_id=?", (fid, actor)
            )
        elif action == "invite" and current in ("owner", "leader", "recruit") and not other:
            await conn.execute(
                "INSERT INTO faction_invites VALUES(?,?,?) ON CONFLICT(faction_id,user_id) "
                "DO UPDATE SET inviter=excluded.inviter",
                (fid, target, actor),
            )
        elif (
            action == "rank"
            and current in ("owner", "leader")
            and other
            and other != "owner"
            and actor != target
        ):
            if value not in RANKS or value == "owner" or current == "leader" and other == "leader":
                raise UserError("Нельзя изменить эти полномочия.")
            await conn.execute(
                "UPDATE faction_members SET rank=? WHERE faction_id=? AND user_id=?",
                (value, fid, target),
            )
        elif action == "color" and current in ("owner", "leader"):
            await conn.execute("UPDATE factions SET color=? WHERE id=?", (parse_color(value), fid))
            await queue(conn, fid)
        elif action == "transfer" and current == "owner" and other and target != actor:
            await conn.execute(
                "UPDATE faction_members SET rank='leader' WHERE faction_id=? AND user_id=?",
                (fid, actor),
            )
            await conn.execute(
                "UPDATE faction_members SET rank='owner' WHERE faction_id=? AND user_id=?",
                (fid, target),
            )
        elif (action == "leave" and current and target == actor) or (
            action == "remove"
            and current in ("owner", "leader", "remove")
            and other
            and other != "owner"
            and target != actor
            and (
                current == "owner"
                or (other != "leader" and (current == "leader" or other == "member"))
            )
        ):
            if (
                current == "owner"
                and action == "leave"
                and await fetch_one(
                    conn,
                    "SELECT 1 FROM faction_members WHERE faction_id=? AND user_id!=?",
                    (fid, actor),
                )
            ):
                raise UserError("Перед выходом передайте руководство другому участнику.")
            await conn.execute(
                "DELETE FROM faction_members WHERE faction_id=? AND user_id=?", (fid, target)
            )
            await queue(conn, fid, target)
            if action == "leave" and current == "owner":
                await conn.execute("DELETE FROM faction_invites WHERE faction_id=?", (fid,))
                await queue(conn, fid)
        else:
            raise UserError("Проверьте свои полномочия и членство выбранного участника.")
        if action in ("rank", "leave", "remove") and await rank(target) not in (
            "owner",
            "leader",
            "recruit",
        ):
            await conn.execute(
                "DELETE FROM faction_invites WHERE faction_id=? AND inviter=?", (fid, target)
            )
        await record_change(
            conn,
            actor,
            "edit",
            "faction." + action,
            "faction",
            fid,
            {"target": target, "value": value},
        )


async def sync_roles(bot):
    guild = bot.get_guild(bot.config.guild_id)
    if not guild or guild.unavailable:
        return
    jobs = await bot.db.rows(
        "SELECT * FROM faction_sync WHERE retry_at<=unixepoch() "
        "ORDER BY retry_at,faction_id,user_id LIMIT 20"
    )
    for job in jobs:
        fid, uid = job["faction_id"], job["user_id"]
        row = await bot.db.one("SELECT * FROM factions WHERE id=?", (fid,))
        if not row:
            continue
        try:
            await sync_one(bot, guild, row, uid)
        except (discord.HTTPException, UserError) as exc:
            log.warning("Faction role sync %s/%s: %s", fid, uid, exc)
            await bot.db.write(
                "UPDATE faction_sync SET retry_at=unixepoch()+120 WHERE faction_id=? "
                "AND user_id=? AND revision=?",
                (fid, uid, job["revision"]),
            )
            continue
        await bot.db.write(
            "DELETE FROM faction_sync WHERE faction_id=? AND user_id=? AND revision=?",
            (fid, uid, job["revision"]),
        )


async def sync_one(bot, guild, row, uid):
    db = bot.db
    fid = row["id"]
    active = await db.one("SELECT 1 FROM faction_members WHERE faction_id=? LIMIT 1", (fid,))
    role = guild.get_role(row["role_id"]) if row["role_id"] else None
    if row["role_id"] and role is None or row["creating"] and not row["role_id"]:
        roles = await guild.fetch_roles()
        role = next(
            (
                r
                for r in roles
                if (r.id == row["role_id"] if row["role_id"] else r.name == row["marker"])
            ),
            None,
        )
    if not role and not active:
        await db.write("DELETE FROM factions WHERE id=?", (fid,))
        return
    if not role:
        if uid or row["creating"] > time.time() - 300 and not row["role_id"]:
            raise UserError("Ожидается подтверждение создания роли.")
        await db.write("UPDATE factions SET creating=unixepoch(),role_id=NULL WHERE id=?", (fid,))
        try:
            role = await guild.create_role(
                name=row["marker"],
                colour=discord.Colour(row["color"]),
                permissions=discord.Permissions.none(),
                reason="Фракция Julian",
            )
        except discord.HTTPException as exc:
            if 400 <= exc.status < 500:
                await db.write("UPDATE factions SET creating=0 WHERE id=?", (fid,))
            raise
    if role.id != row["role_id"]:
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE factions SET role_id=?,creating=0 WHERE id=?", (role.id, fid)
            )
            for member in await conn.execute_fetchall(
                "SELECT user_id FROM faction_members WHERE faction_id=?", (fid,)
            ):
                await queue(conn, fid, member["user_id"])
    settings = await db.one("SELECT restriction_role FROM settings WHERE id=1")
    if (
        role.id
        in (
            guild.id,
            bot.config.organizer_role_id,
            bot.config.event_role_id,
            (settings or {}).get("restriction_role"),
        )
        or role.managed
        or role.permissions.value
        or role >= guild.me.top_role
    ):
        raise UserError("Проверьте права, назначение и положение роли фракции.")
    if not active:
        await role.delete(reason="Фракция распущена")
        await db.write("DELETE FROM factions WHERE id=?", (fid,))
    elif not uid:
        if role.name != row["name"] or role.colour.value != row["color"]:
            await role.edit(
                name=row["name"], colour=discord.Colour(row["color"]), reason="Настройки фракции"
            )
    else:
        try:
            member = await guild.fetch_member(uid)
        except discord.NotFound:
            return
        wanted = await db.one(
            "SELECT 1 FROM faction_members WHERE faction_id=? AND user_id=?", (fid, uid)
        )
        if bool(wanted) != any(r.id == role.id for r in member.roles):
            method = member.add_roles if wanted else member.remove_roles
            await method(role, reason="Членство во фракции Julian")
