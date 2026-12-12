"""Аварийное снятие и возврат прав ролей одного сервера."""

import discord
from discord import app_commands

from .access import curator, require_home, verified_member
from .domain import UserError, record_change
from .ui import consume_confirmation, error_reply

FLAGS = """
administrator manage_roles manage_channels manage_guild manage_webhooks
kick_members ban_members moderate_members manage_messages manage_threads
manage_events manage_expressions manage_nicknames mute_members deafen_members
move_members pin_messages mention_everyone view_audit_log view_guild_insights
view_creator_monetization_analytics bypass_slowmode set_voice_channel_status
create_events create_expressions
""".split()
MASK = discord.Permissions(**dict.fromkeys(FLAGS, True)).value


async def refresh_protection(bot):
    rows = await bot.db.rows(
        "SELECT role_id FROM role_guard UNION SELECT setup_role_id FROM instance "
        "UNION SELECT publication_role_id FROM instance "
        "UNION SELECT value FROM instance,json_each(moderation_roles) "
        "UNION SELECT value FROM instance,json_each(support_roles)"
    )
    bot.protected_role_ids = {r["role_id"] for r in rows if r["role_id"]}


async def state(bot):
    return await bot.db.one(
        "SELECT setup_role_id,curator_user_id,guard_epoch,guard_state FROM instance WHERE id=1"
    )


async def authorize(bot, interaction, *, owner=False, fresh=False):
    require_home(bot, interaction)
    guild, member = interaction.guild, interaction.user
    if fresh:
        member = await verified_member(guild, member.id)
    if owner:
        if member and not member.bot and member.id == guild.owner_id:
            return
        raise UserError("Только владелец сервера.")
    cfg = await state(bot)
    if not curator(guild, member, cfg["setup_role_id"], cfg["curator_user_id"]):
        raise UserError("Нужны полномочия «Куратор Julian».")


async def appoint(bot, guild, actor, rid, uid=None):
    if actor != guild.owner_id:
        raise UserError("Только владелец сервера назначает куратора Julian.")
    if uid is not None and not await verified_member(guild, uid):
        raise UserError("Выбери участника сервера.")
    async with bot.db.transaction() as conn:
        if rid is not None:
            role = guild.get_role(rid)
            conflicts = await conn.execute_fetchall(
                """SELECT role_id FROM managed_roles UNION SELECT role_id FROM factions
                UNION SELECT restriction_role FROM settings
                UNION SELECT restriction_role_id FROM instance
                UNION SELECT event_role_id FROM instance"""
            )
            if (
                not role
                or role.managed
                or rid in (guild.id, bot.config.event_role_id)
                or any(row[0] == rid for row in conflicts)
            ):
                raise UserError("Выбери обычную роль, которую Julian не выдаёт участникам.")
        await conn.execute(
            "UPDATE instance SET setup_role_id=?,curator_user_id=?,"
            "guard_epoch=guard_epoch+1,revision=revision+1 WHERE id=1",
            (rid, uid),
        )
        await record_change(
            conn, actor, "settings", "guard.curator", "guild", guild.id, {"role": rid, "user": uid}
        )
    from dataclasses import replace

    bot.config = replace(bot.config, setup_role_id=rid, curator_user_id=uid)
    await refresh_protection(bot)


def grants(channel):
    return {
        target.id: tuple(p.value for p in ow.pair()) for target, ow in channel.overwrites.items()
    }


async def inventory(guild):
    roles = {r.id: r for r in await guild.fetch_roles()}
    channels = {c.id: c for c in await guild.fetch_channels()}
    me = await guild.fetch_member(guild.me.id)
    own = [roles[r.id] for r in me.roles if r.id in roles]
    top = max(own)
    fixed = {r.id for r in roles.values() if r.managed or r >= top}
    retained = discord.Permissions.none()
    for r in own:
        if r.id in fixed:
            retained.value |= r.permissions.value
    if retained.administrator:
        retained = discord.Permissions.all()
    if not retained.manage_roles:
        raise UserError("Julian нужно право управления ролями на собственной верхней роли.")
    pairs = {cid: grants(ch) for cid, ch in channels.items()}
    values = {(rid, 0): (r.permissions.value, 0) for rid, r in roles.items()}
    for cid, overwrites in pairs.items():
        for rid, pair in overwrites.items():
            if rid in roles:
                values[rid, cid] = pair
    return roles, channels, fixed, retained.value, pairs, values


def plan(snapshot):
    _, channels, fixed, retained, pairs, values = snapshot
    rows, skipped = [], set()
    for (rid, cid), (allow, deny) in values.items():
        if not allow & MASK:
            continue
        if rid in fixed or allow & MASK & ~retained:
            skipped.add(rid)
            continue
        if cid and pairs.get(channels[cid].category_id) == pairs[cid]:
            continue  # Discord propagates category edits to synchronized children.
        rows.append((rid, cid, allow, deny))
    return rows, skipped


def unavailable(skipped):
    if not skipped:
        return ""
    return (
        f" Права остались у ролей вне доступа Julian ({len(skipped)}): "
        + ", ".join(f"<@&{rid}>" for rid in sorted(skipped)[:20])
        + ". Проверь иерархию и разрешения бота."
    )


async def apply_entry(bot, snapshot, row, restore):
    roles, channels, fixed, retained, _, values = snapshot
    rid, cid = row["role_id"], row["channel_id"]
    if rid not in roles or (cid and cid not in channels):
        return "deleted"
    allow, deny = values.get((rid, cid), (0, 0))
    bits = row["granted"] & MASK
    target = allow | bits if restore else allow & ~bits
    if not restore and row["step"] in ("planned", "untouched") and not allow & bits:
        return "untouched"
    if target == allow or (restore and row["step"] in ("planned", "untouched")):
        return "done"
    if rid in fixed or bits & ~retained or (restore and deny & bits):
        return "pending"
    if not restore:
        # A lost HTTP response must be recoverable after restart.
        await bot.db.write(
            "UPDATE role_guard SET step='attempted' WHERE role_id=? AND channel_id=?", (rid, cid)
        )
    reason = "Julian: " + ("возврат прав ролей" if restore else "аварийное снятие прав ролей")
    permissions = discord.Permissions(target)
    if cid:
        overwrite = discord.PermissionOverwrite.from_pair(permissions, discord.Permissions(deny))
        await channels[cid].set_permissions(roles[rid], overwrite=overwrite, reason=reason)
    else:
        result = await roles[rid].edit(permissions=permissions, reason=reason)
        if result.permissions.value != target:
            return "pending"
    return "done"


async def execute(bot, interaction, restore, epoch):
    guild, actor = interaction.guild, interaction.user.id
    async with bot.roles.lock:
        await authorize(bot, interaction, fresh=True)
        current = await state(bot)
        mode = current["guard_state"]
        if epoch != current["guard_epoch"]:
            raise UserError("Состояние изменилось. Вызови команду заново.")
        if restore and mode == "idle":
            raise UserError("Нет сохранённых прав для восстановления.")
        if not restore and mode == "restoring":
            raise UserError("Сначала закончи восстановление прав.")
        snapshot = await inventory(guild)
        rows, skipped = plan(snapshot)
        await authorize(bot, interaction, fresh=True)
        operation = "guard.restore" if restore else "guard.lock"
        async with bot.db.transaction() as conn:
            if mode == "idle":
                if not rows:
                    return "Нет доступных прав для снятия." + unavailable(skipped)
                await conn.executemany(
                    "INSERT INTO role_guard(role_id,channel_id,granted,denied) VALUES(?,?,?,?)",
                    rows,
                )
            await conn.execute(
                "UPDATE instance SET guard_state=?,guard_epoch=guard_epoch+1 WHERE id=1",
                ("restoring" if restore else "locked",),
            )
            await record_change(
                conn, actor, "settings", operation, "guild", guild.id, {"epoch": epoch}
            )
        await refresh_protection(bot)
        entries = await bot.db.rows(
            "SELECT * FROM role_guard ORDER BY channel_id ASC, (granted & ?) DESC",
            (discord.Permissions(administrator=True).value,),
        )
        failed, deleted = [], []
        final_step = "returned" if restore else "locked"
        for row in entries:
            if restore and row["step"] == final_step:
                continue
            rid, cid = row["role_id"], row["channel_id"]
            try:
                outcome = await apply_entry(bot, snapshot, row, restore)
            except discord.Forbidden:
                if not restore and row["step"] == "planned":
                    # A definite refusal did not change Discord. Do not grant on rollback.
                    await bot.db.write(
                        "UPDATE role_guard SET step='planned' WHERE role_id=? AND channel_id=?",
                        (rid, cid),
                    )
                outcome = "pending"
            except (discord.HTTPException, OSError, TimeoutError):
                outcome = "pending"
            if outcome == "pending":
                failed.append(f"{rid}/{cid}" if cid else str(rid))
                continue
            if outcome == "deleted":
                deleted.append(rid)
            await bot.db.write(
                "UPDATE role_guard SET step=? WHERE role_id=? AND channel_id=?",
                ("untouched" if outcome == "untouched" else final_step, rid, cid),
            )
        async with bot.db.transaction() as conn:
            if restore and not failed:
                await conn.execute("DELETE FROM role_guard")
                await conn.execute("UPDATE instance SET guard_state='idle' WHERE id=1")
            await record_change(
                conn,
                actor,
                "settings",
                operation + ".result",
                "guild",
                guild.id,
                {"pending": len(failed), "deleted": len(deleted), "total": len(entries)},
            )
        await refresh_protection(bot)
        msg = "Возврат прав" if restore else "Снятие прав"
        msg += f" · записей в снимке: {len(entries)}."
        if failed:
            msg += (
                f" Не завершено: {len(failed)}. Проверь права и повтори команду. ID: "
                + ", ".join(failed[:10])
            )
        else:
            msg += " Обработка снимка завершена."
        if deleted:
            msg += f" Удалённые роли или каналы пропущены: {len(deleted)}."
        if not restore:
            msg += unavailable(skipped)
            covered = {(r["role_id"], r["channel_id"]) for r in entries}
            extra = {rid for rid, cid, _, _ in rows if (rid, cid) not in covered}
            if extra:
                msg += f" Вне исходного снимка осталось ролей с правами: {len(extra)}."
        return msg


class GuardConfirmation(discord.ui.View):
    def __init__(self, bot, actor, action, epoch, rid=None, uid=None):
        super().__init__(timeout=90)
        self.bot, self.actor, self.action, self.epoch, self.rid = bot, actor, action, epoch, rid
        self.uid = uid

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)

    @discord.ui.button(label="Подтвердить", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        require_home(self.bot, interaction)
        if interaction.user.id != self.actor:
            raise UserError("Вызови команду заново.")
        await authorize(self.bot, interaction, owner=self.action == "curator")
        if not await consume_confirmation(self, interaction):
            return
        if self.action == "curator":
            async with self.bot.roles.lock:
                await authorize(self.bot, interaction, owner=True, fresh=True)
                if (await state(self.bot))["guard_epoch"] != self.epoch:
                    raise UserError("Состояние изменилось. Вызови команду заново.")
                await appoint(self.bot, interaction.guild, self.actor, self.rid, self.uid)
            msg = "Полномочия куратора Julian обновлены."
        else:
            msg = await execute(self.bot, interaction, self.action == "restore", self.epoch)
        await interaction.edit_original_response(content=msg, view=None)


def install_guard(bot, service):
    def check(owner):
        async def predicate(interaction):
            try:
                await authorize(bot, interaction, owner=owner)
            except UserError as exc:
                raise app_commands.CheckFailure(str(exc)) from exc
            return True

        return predicate

    async def preview(interaction, action, rid=None, uid=None):
        await authorize(bot, interaction, owner=action == "curator")
        current = await state(bot)
        mode = current["guard_state"]
        if action == "curator":
            assigned = " ".join(
                val for val in (f"<@&{rid}>" if rid else "", f"<@{uid}>" if uid else "") if val
            )
            message = (
                f"Доверить {assigned} настройки Julian и аварийное управление правами?"
                if assigned
                else "Оставить полномочия куратора только владельцу?"
            )
        elif action == "restore":
            if mode == "idle":
                raise UserError("Нет сохранённых прав для восстановления.")
            message = (
                "Вернуть снятые права, включая администраторские? "
                "Проверь, кто сейчас состоит в этих ролях."
            )
        else:
            if mode == "restoring":
                raise UserError("Сначала закончи восстановление прав.")
            message = (
                "Снять права управления и администратора у доступных ролей и в каналах? "
                "Исключения — владелец, интеграции, роли не ниже Julian и личные права. "
                "Возврат — /с сервис восстановить."
            )
            if mode == "locked":
                message = "Продолжить снятие прав по прежнему снимку? Новые роли в него не попадут."
        view = GuardConfirmation(bot, interaction.user.id, action, current["guard_epoch"], rid, uid)
        await interaction.response.send_message(message, view=view, ephemeral=True)

    @service.command(name="куратор", description="Назначить куратора Julian")
    async def commander(
        interaction: discord.Interaction,
        роль: discord.Role | None = None,
        участник: discord.Member | None = None,
    ):
        await preview(
            interaction, "curator", роль.id if роль else None, участник.id if участник else None
        )

    @service.command(name="заблокировать", description="Снять права управления")
    async def lockdown(interaction: discord.Interaction):
        await preview(interaction, "lock")

    @service.command(name="восстановить", description="Вернуть права ролей")
    async def restore(interaction: discord.Interaction):
        await preview(interaction, "restore")

    from .purge import install_purge

    commands = (commander, lockdown, restore, install_purge(bot, service))
    for command in commands:
        command.add_check(check(command is commander))
    return commands
