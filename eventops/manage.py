"""Команды владельца и приватный журнал Julian."""

import discord
from discord import app_commands

from .access import require_owner, require_setup
from .domain import UserError
from .recovery import apply_restore, original
from .ui import SafeView, consume_confirmation, escaped


class UndoConfirm(SafeView):
    def __init__(self, bot, user, action, reason):
        super().__init__(bot, user)
        self.action, self.reason = action, reason

    @discord.ui.button(label="Восстановить", style=discord.ButtonStyle.danger)
    async def restore(self, interaction, button):
        require_owner(self.bot, interaction)
        if interaction.user.id != self.user_id:
            raise UserError("Открой собственный предпросмотр.")
        if not await consume_confirmation(self, interaction):
            return
        moved = await apply_restore(self.bot.db, self.action, self.user_id, self.reason)
        if moved:
            from .live_tasks import refresh_panels

            await refresh_panels(self.bot, moved)
        await interaction.edit_original_response(content="Действие восстановлено.", view=None)


def install_management(bot, service):
    @service.command(name="откат", description="Восстановить изменение")
    @app_commands.describe(действие="Номер действия из закрытого канала")
    async def undo(interaction: discord.Interaction, действие: int, причина: str):
        require_owner(bot, interaction)
        if not причина.strip():
            raise UserError("Укажи причину восстановления.")
        await interaction.response.defer(ephemeral=True)
        async with bot.db.transaction() as conn:
            row = await original(conn, bot.config.guild_id, действие)
        await interaction.followup.send(
            f"Восстановить #{row['id']} · {row['operation']}?\n{escaped(причина)[:240]}",
            view=UndoConfirm(bot, interaction.user.id, действие, причина),
            ephemeral=True,
        )

    @service.command(name="диагностика", description="Сверка, очередь и хранение")
    async def diagnostics(
        interaction: discord.Interaction,
    ):
        require_setup(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        settings = await bot.db.one(
            "SELECT undo_days,audit_days,feedback_days,rep_first,rep_extra,rep_max "
            "FROM instance WHERE id=1"
        )
        queues = await bot.db.rows("SELECT status,count(*) AS n FROM deliveries GROUP BY status")
        sync = bot.roles.last_success
        stamp = f"<t:{sync}:R>" if sync else "ещё не завершена"
        await interaction.followup.send(
            f"Сверка ролей · {stamp}\n"
            f"Хранение · откат {settings['undo_days']} дней, "
            f"приём отзывов {settings['feedback_days']} дней\n"
            "Очередь · " + (", ".join(f"{r['status']} {r['n']}" for r in queues) or "пусто"),
            ephemeral=True,
        )
