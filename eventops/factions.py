"""Faction membership and durable Discord role synchronization."""

import logging
import re
import time
from uuid import uuid4

import discord

from .domain import UserError, clean_entry, fetch_one, group_key, record_change

log = logging.getLogger(__name__)
INVITE, REMOVE, COLOR, ASSIGN, TRANSFER = 1, 2, 4, 8, 16
RIGHTS = {
    INVITE: "Приглашать",
    REMOVE: "Исключать",
    COLOR: "Менять цвет",
    ASSIGN: "Назначать полномочия",
    TRANSFER: "Передавать руководство",
}
ALL_RIGHTS = sum(RIGHTS)


def parse_color(value):
    raw = value.strip()
    if re.fullmatch(r"#[a-fA-F0-9]{6}", raw):
        return int(raw[1:], 16)
    if re.fullmatch(r"[0-9]{1,8}", raw) and int(raw) <= 0xFFFFFF:
        return int(raw)
    raise UserError("Укажите цвет sRGB, например #F22F23.")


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
        if await fetch_one(conn, "SELECT 1 FROM faction_members WHERE user_id=?", (actor,)):
            raise UserError("Сначала выйдите из своей фракции.")
        if await fetch_one(conn, "SELECT 1 FROM factions WHERE name_key=?", (group_key(name),)):
            raise UserError("Это название фракции занято.")
        cur = await conn.execute(
            "INSERT INTO factions(name,name_key,color,marker) VALUES(?,?,?,?)",
            (name, group_key(name), color, "Julian-" + uuid4().hex),
        )
        fid = cur.lastrowid
        await conn.execute(
            "INSERT INTO faction_members(faction_id,user_id,rank) VALUES(?,?,'owner')", (fid, actor)
        )
        await conn.execute("DELETE FROM faction_invites WHERE user_id=?", (actor,))
        await queue(conn, fid)
        await queue(conn, fid, actor)
        await record_change(conn, actor, "create", "faction.create", "faction", fid, {"name": name})
        return fid


async def membership(conn, uid):
    return await fetch_one(
        conn,
        "SELECT m.*,coalesce(t.flags,0) flags FROM faction_members m LEFT JOIN faction_templates t "
        "ON t.id=m.template_id AND t.faction_id=m.faction_id WHERE m.user_id=?",
        (uid,),
    )


def allowed(member, permission):
    return member and (member["rank"] == "owner" or member["flags"] & permission)


async def save_template(db, fid, actor, name, flags, *, template_id=None):
    name = clean_entry(name, 40, "Название шаблона")
    if flags < 1 or flags & ~ALL_RIGHTS:
        raise UserError("Выберите хотя бы одно доступное полномочие.")
    async with db.transaction() as conn:
        owner = await membership(conn, actor)
        if not owner or owner["faction_id"] != fid or owner["rank"] != "owner":
            raise UserError("Шаблоны создаёт и меняет глава фракции.")
        rows = [
            dict(r)
            for r in await conn.execute_fetchall(
                "SELECT id,name_key FROM faction_templates WHERE faction_id=?", (fid,)
            )
        ]
        if any(r["name_key"] == group_key(name) and r["id"] != template_id for r in rows):
            raise UserError("Шаблон с таким названием уже есть.")
        if template_id is None:
            if len(rows) >= 3:
                raise UserError("Во фракции может быть до трёх шаблонов.")
            cur = await conn.execute(
                "INSERT INTO faction_templates(faction_id,name,name_key,flags) VALUES(?,?,?,?)",
                (fid, name, group_key(name), flags),
            )
            template_id = cur.lastrowid
        else:
            cur = await conn.execute(
                "UPDATE faction_templates SET name=?,name_key=?,flags=? "
                "WHERE faction_id=? AND id=?",
                (name, group_key(name), flags, fid, template_id),
            )
            if not cur.rowcount:
                raise UserError("Шаблон недоступен.")
        await clear_invalid_invites(conn, fid)
        await record_change(
            conn,
            actor,
            "edit",
            "faction.template",
            "faction",
            fid,
            {"template": template_id, "name": name, "flags": flags},
        )
        return template_id


async def clear_invalid_invites(conn, fid):
    await conn.execute(
        "DELETE FROM faction_invites WHERE faction_id=? AND inviter NOT IN ("
        "SELECT m.user_id FROM faction_members m LEFT JOIN faction_templates t "
        "ON t.id=m.template_id WHERE m.faction_id=? AND (m.rank='owner' OR (t.flags & ?) != 0))",
        (fid, fid, INVITE),
    )


async def leave_member(conn, fid, uid):
    await conn.execute("DELETE FROM faction_members WHERE faction_id=? AND user_id=?", (fid, uid))
    await queue(conn, fid, uid)
    if not await fetch_one(conn, "SELECT 1 FROM faction_members WHERE faction_id=?", (fid,)):
        # Keep the cleanup receipt until Discord removes the role; release the name immediately.
        await conn.execute("DELETE FROM faction_invites WHERE faction_id=?", (fid,))
        removed = await conn.execute(
            "DELETE FROM factions WHERE id=? AND role_id IS NULL AND creating=0", (fid,)
        )
        if not removed.rowcount:
            await conn.execute("UPDATE factions SET name_key=char(0)||marker WHERE id=?", (fid,))
            await queue(conn, fid)


async def member_departed(db, uid):
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM faction_invites WHERE user_id=?", (uid,))
        member = await membership(conn, uid)
        if not member:
            return
        fid = member["faction_id"]
        await leave_member(conn, fid, uid)
        if member["rank"] == "owner":
            await conn.execute(
                "UPDATE faction_members SET rank='owner',template_id=NULL WHERE rowid=("
                "SELECT m.rowid FROM faction_members m LEFT JOIN faction_templates t "
                "ON m.template_id=t.id WHERE m.faction_id=? "
                "ORDER BY ((coalesce(t.flags,0) & ?) != 0) DESC,m.rowid LIMIT 1)",
                (fid, TRANSFER | ASSIGN),
            )
        await clear_invalid_invites(conn, fid)
        await record_change(conn, uid, "edit", "faction.depart", "faction", fid, {})


async def change(db, fid, actor, action, target=None, value=None):
    target = actor if target is None else target
    async with db.transaction() as conn:
        current = await membership(conn, actor)
        other = await membership(conn, target)
        if action in ("accept", "decline"):
            invite = await fetch_one(
                conn,
                "SELECT inviter FROM faction_invites WHERE faction_id=? AND user_id=?",
                (fid, actor),
            )
            if not invite or target != actor:
                raise UserError("Приглашение недоступно.")
            if action == "decline":
                await conn.execute(
                    "DELETE FROM faction_invites WHERE faction_id=? AND user_id=?", (fid, actor)
                )
            else:
                inviter = await membership(conn, invite["inviter"])
                if current:
                    raise UserError("Сначала выйдите из своей фракции.")
                if not inviter or inviter["faction_id"] != fid or not allowed(inviter, INVITE):
                    raise UserError("Пригласивший больше не может принимать участников.")
                await conn.execute(
                    "INSERT INTO faction_members(faction_id,user_id,rank) VALUES(?,?,'member')",
                    (fid, actor),
                )
                await conn.execute("DELETE FROM faction_invites WHERE user_id=?", (actor,))
                await queue(conn, fid, actor)
        elif not current or current["faction_id"] != fid:
            raise UserError("Управление доступно участникам этой фракции.")
        elif action == "invite" and allowed(current, INVITE):
            if other:
                raise UserError("Этот участник уже состоит во фракции.")
            await conn.execute(
                "INSERT INTO faction_invites VALUES(?,?,?) ON CONFLICT(faction_id,user_id) "
                "DO UPDATE SET inviter=excluded.inviter",
                (fid, target, actor),
            )
        elif action == "color" and allowed(current, COLOR):
            await conn.execute("UPDATE factions SET color=? WHERE id=?", (parse_color(value), fid))
            await queue(conn, fid)
        elif action == "delete_template" and current["rank"] == "owner":
            cur = await conn.execute(
                "DELETE FROM faction_templates WHERE faction_id=? AND id=?", (fid, value)
            )
            if not cur.rowcount:
                raise UserError("Шаблон недоступен.")
        elif action == "leave" and actor == target:
            if current["rank"] == "owner" and await fetch_one(
                conn,
                "SELECT 1 FROM faction_members WHERE faction_id=? AND user_id!=?",
                (fid, actor),
            ):
                raise UserError("Перед выходом передайте руководство другому участнику.")
            await leave_member(conn, fid, actor)
        elif not other or other["faction_id"] != fid or other["rank"] == "owner" or target == actor:
            raise UserError("Выберите другого участника своей фракции.")
        elif action == "transfer" and allowed(current, TRANSFER):
            await conn.execute(
                "UPDATE faction_members SET rank='member',template_id=NULL "
                "WHERE faction_id=? AND rank='owner'",
                (fid,),
            )
            await conn.execute(
                "UPDATE faction_members SET rank='owner',template_id=NULL WHERE user_id=?",
                (target,),
            )
        elif action == "rank" and allowed(current, ASSIGN):
            template = (
                await fetch_one(
                    conn,
                    "SELECT flags FROM faction_templates WHERE faction_id=? AND id=?",
                    (fid, value),
                )
                if value
                else None
            )
            if value and not template:
                raise UserError("Шаблон недоступен.")
            if current["rank"] != "owner" and (
                other["flags"] & (ASSIGN | TRANSFER)
                or ((template or {}).get("flags", 0) | other["flags"]) & ~current["flags"]
            ):
                raise UserError("Эти полномочия назначает глава фракции.")
            await conn.execute(
                "UPDATE faction_members SET template_id=? WHERE user_id=?", (value or None, target)
            )
        elif action == "remove" and allowed(current, REMOVE):
            if (
                current["rank"] != "owner"
                and other["flags"]
                and (
                    not allowed(current, ASSIGN)
                    or other["flags"] & (ASSIGN | TRANSFER)
                    or other["flags"] & ~current["flags"]
                )
            ):
                raise UserError("Этого участника может исключить глава фракции.")
            await leave_member(conn, fid, target)
        else:
            raise UserError("У вас нет полномочий для этого действия.")
        if action in ("rank", "leave", "remove", "transfer", "delete_template"):
            await clear_invalid_invites(conn, fid)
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
        async with db.transaction() as conn:
            claim = await conn.execute(
                "UPDATE factions SET creating=unixepoch(),role_id=NULL WHERE id=? "
                "AND EXISTS(SELECT 1 FROM faction_members WHERE faction_id=?)",
                (fid, fid),
            )
            if not claim.rowcount:
                return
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
            getattr(bot.config, "setup_role_id", None),
            (settings or {}).get("restriction_role"),
        )
        or role.id in getattr(bot, "protected_role_ids", ())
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
