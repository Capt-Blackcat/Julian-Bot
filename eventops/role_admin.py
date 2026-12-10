"""Владелец разрешает только безопасные роли, которыми Julian может управлять."""

from typing import Literal

import discord

from .access import require_owner, staff, unsafe_permissions
from .domain import UserError, record_change
from .ui import SafeView, consume_confirmation, require_organizer


def safe_role(bot, guild, role_id):
    role = guild.get_role(role_id)
    if (
        not role
        or role.id in getattr(bot, "protected_role_ids", ())
        or role.is_default()
        or role.managed
        or role.id
        in (
            bot.config.organizer_role_id,
            bot.config.event_role_id,
            getattr(bot.config, "setup_role_id", None),
        )
        or unsafe_permissions(role.permissions)
        or role >= guild.me.top_role
        or not guild.me.guild_permissions.manage_roles
    ):
        raise UserError("Роль должна быть обычной, безопасной и ниже роли Julian.")
    return role


class ConfirmRole(SafeView):
    def __init__(self, bot, user, role, action, target):
        super().__init__(bot, user)
        self.role, self.action, self.target = role, action, target

    @discord.ui.button(label="Подтвердить изменение роли", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        guild = interaction.guild
        if not await consume_confirmation(self, interaction):
            return
        async with self.bot.roles.lock:
            if self.action in ("разрешить", "запретить"):
                require_owner(self.bot, interaction)
                async with self.bot.db.transaction() as conn:
                    if self.action == "разрешить":
                        if await conn.execute_fetchall(
                            "SELECT 1 FROM factions WHERE role_id=?", (self.role,)
                        ):
                            raise UserError("Эта роль выдаётся через членство во фракции.")
                        role = safe_role(self.bot, guild, self.role)
                        req = await conn.execute(
                            "INSERT OR IGNORE INTO managed_roles VALUES(?)", (role.id,)
                        )
                    else:
                        req = await conn.execute(
                            "DELETE FROM managed_roles WHERE role_id=?", (self.role,)
                        )
                    if req.rowcount:
                        await record_change(
                            conn,
                            self.user_id,
                            "settings",
                            "role.allowlist",
                            "role",
                            self.role,
                            {"allowed": self.action == "разрешить"},
                        )
            else:
                if not await self.bot.db.one(
                    "SELECT 1 FROM managed_roles WHERE role_id=?", (self.role,)
                ):
                    raise UserError("Владелец ещё не разрешил эту роль.")
                mod = await guild.fetch_member(self.user_id)
                if not staff(guild, mod, self.bot.config.organizer_role_id):
                    raise UserError("Действие недоступно.")
                role = safe_role(self.bot, guild, self.role)
                target = await guild.fetch_member(self.target)
                if (
                    target.bot
                    or target.top_role >= guild.me.top_role
                    or target.id == guild.owner_id
                ):
                    raise UserError("Выбери участника, чьи роли Julian вправе менять.")
                grant = self.action == "выдать"
                if (role in target.roles) != grant:
                    action = target.add_roles if grant else target.remove_roles
                    await action(role, reason=f"Подтверждённое действие Julian {self.user_id}")
                    async with self.bot.db.transaction() as conn:
                        await record_change(
                            conn,
                            self.user_id,
                            "settings",
                            "role.update",
                            "member",
                            target.id,
                            {"role": role.id, "present": grant},
                        )
        await interaction.edit_original_response(content="Состояние роли обновлено.", view=None)


def install_roles(bot, org):
    @org.command(name="роль", description="Управление ролями")
    async def role(
        interaction: discord.Interaction,
        действие: Literal["разрешить", "запретить", "выдать", "снять"],
        роль: discord.Role,
        участник: discord.Member | None = None,
    ):
        require_organizer(bot, interaction)
        if действие in ("разрешить", "запретить"):
            require_owner(bot, interaction)
        elif not участник:
            raise UserError("Укажи участника.")
        if действие != "запретить":
            safe_role(bot, interaction.guild, роль.id)
        view = ConfirmRole(
            bot, interaction.user.id, роль.id, действие, участник.id if участник else None
        )
        await interaction.response.send_message(
            f"Действие · {действие} · {роль.mention}"
            + (f" · {участник.mention}" if участник else ""),
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
