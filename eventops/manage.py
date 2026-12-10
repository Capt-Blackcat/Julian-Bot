"""Команды владельца и приватный журнал Julian."""

import json

import discord
from discord import app_commands

from .access import require_owner
from .domain import UserError, record_change
from .recovery import CATEGORIES, RESTORABLE, apply_restore, original, search_changes
from .ui import SafeView, consume_confirmation, escaped, require_organizer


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
        await apply_restore(self.bot.db, self.action, self.user_id, self.reason)
        await interaction.edit_original_response(content="Действие восстановлено.", view=None)


class GrepView(SafeView):
    def __init__(self, bot, user, filters):
        super().__init__(bot, user)
        self.filters = filters
        self.cursors = [None]
        self.next_cursor = None

    async def render(self):
        rows = await search_changes(self.bot.db, **self.filters, before=self.cursors[-1], limit=9)
        self.next_cursor = (rows[7]["created"], rows[7]["id"]) if len(rows) > 8 else None
        self.back.disabled = len(self.cursors) == 1
        self.more.disabled = self.next_cursor is None
        embed = discord.Embed(title="Греп · журнал Julian", color=0xA878FF)
        for row in rows[:8]:
            category = CATEGORIES.get(row["category"], row["category"])
            actor = f"<@{row['actor_id']}>" if row["actor_id"] else "Discord / Julian"
            undo = "восстановление по условиям" if row["operation"] in RESTORABLE else "необратимо"
            embed.add_field(
                name=f"#{row['id']} · {category}",
                value=(
                    f"{actor} · <t:{row['created']}:f>\n{row['operation']} · "
                    f"{row['object_type']} #{row['object_id']} · {row['result']} · {undo}"
                ),
                inline=False,
            )
        if not rows:
            embed.description = "Записей по этим фильтрам нет."
        return embed

    @discord.ui.button(label="‹")
    async def back(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        if len(self.cursors) > 1:
            self.cursors.pop()
        await interaction.response.edit_message(embed=await self.render(), view=self)

    @discord.ui.button(label="›")
    async def more(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        if self.next_cursor:
            self.cursors.append(self.next_cursor)
        await interaction.response.edit_message(embed=await self.render(), view=self)


def install_management(bot, org):
    @org.command(name="греп", description="Поиск и откат действий")
    @app_commands.choices(
        операция=[app_commands.Choice(name=value, value=key) for key, value in CATEGORIES.items()]
    )
    async def grep(
        interaction: discord.Interaction,
        автор: discord.Member | None = None,
        операция: str | None = None,
        тип: str | None = None,
        объект: int | None = None,
        участник: discord.Member | None = None,
        с: int | None = None,
        по: int | None = None,
        результат: str | None = None,
        поиск: str | None = None,
        действие: int | None = None,
        восстановить: int | None = None,
        причина: str | None = None,
    ):
        require_organizer(bot, interaction)
        if восстановить:
            require_owner(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        if восстановить:
            if not причина or not причина.strip():
                raise UserError("Укажи причину восстановления.")
            async with bot.db.transaction() as conn:
                row = await original(conn, bot.config.guild_id, восстановить)
            await interaction.followup.send(
                f"Действие #{row['id']} · {row['operation']} · объект #{row['object_id']}\n"
                f"Причина · {escaped(причина)[:240]}",
                view=UndoConfirm(bot, interaction.user.id, восстановить, причина),
                ephemeral=True,
            )
            return
        if действие:
            row = await bot.db.one(
                "SELECT * FROM changes WHERE id=? AND guild_id=?", (действие, bot.config.guild_id)
            )
            if not row:
                raise UserError("Запись недоступна.")
            data = json.loads(row["detail"])
            pretty = escaped(json.dumps(data, ensure_ascii=False, indent=2))
            embed = discord.Embed(
                title=f"Действие #{действие}",
                description=f"{row['operation']} · объект #{row['object_id']}\n{pretty[:3500]}",
                color=0xA878FF,
            )
            await interaction.followup.send(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return
        if с is not None and по is not None and по < с:
            raise UserError("Конец диапазона должен быть не раньше начала.")
        filters = dict(
            author=автор.id if автор else None,
            category=операция,
            kind=тип,
            object_id=объект,
            affected=участник.id if участник else None,
            since=с,
            until=по,
            result=результат,
            query=поиск,
        )
        view = GrepView(bot, interaction.user.id, filters)
        await interaction.followup.send(embed=await view.render(), view=view, ephemeral=True)

    @org.get_command("сервис").command(name="диагностика", description="Сверка, очередь и хранение")
    async def diagnostics(
        interaction: discord.Interaction,
        восстановление: app_commands.Range[int, 1, 90] | None = None,
        аудит: app_commands.Range[int, 30, 365] | None = None,
        отзывы: app_commands.Range[int, 1, 90] | None = None,
        первая_санкция: app_commands.Range[int, 1, 90] | None = None,
        продление: app_commands.Range[int, 1, 30] | None = None,
        предел_санкции: app_commands.Range[int, 1, 90] | None = None,
    ):
        require_organizer(bot, interaction)
        updates = {
            k: v
            for k, v in (
                ("undo_days", восстановление),
                ("audit_days", аудит),
                ("feedback_days", отзывы),
                ("rep_first", первая_санкция),
                ("rep_extra", продление),
                ("rep_max", предел_санкции),
            )
            if v is not None
        }
        if updates:
            require_owner(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        if updates:
            async with bot.db.transaction() as conn:
                before = dict(
                    (
                        await conn.execute_fetchall(
                            "SELECT undo_days,audit_days,feedback_days,rep_first,rep_extra,rep_max "
                            "FROM instance WHERE id=1"
                        )
                    )[0]
                )
                effective = before | updates
                if effective["audit_days"] < effective["undo_days"]:
                    raise UserError("Срок аудита должен покрывать срок восстановления.")
                if effective["rep_first"] > effective["rep_max"]:
                    raise UserError("Предел санкции должен покрывать срок первой санкции.")
                await conn.execute(
                    "UPDATE instance SET undo_days=?,audit_days=?,feedback_days=?,"
                    "rep_first=?,rep_extra=?,rep_max=? WHERE id=1",
                    tuple(
                        effective[key]
                        for key in (
                            "undo_days",
                            "audit_days",
                            "feedback_days",
                            "rep_first",
                            "rep_extra",
                            "rep_max",
                        )
                    ),
                )
                await record_change(
                    conn,
                    interaction.user.id,
                    "settings",
                    "retention.edit",
                    "guild",
                    interaction.guild_id,
                    {"before": before, "after": effective},
                )
        settings = await bot.db.one(
            "SELECT undo_days,audit_days,feedback_days,rep_first,rep_extra,rep_max "
            "FROM instance WHERE id=1"
        )
        queues = await bot.db.rows("SELECT status,count(*) AS n FROM deliveries GROUP BY status")
        sync = bot.roles.last_success
        stamp = f"<t:{sync}:R>" if sync else "ещё не завершена"
        await interaction.followup.send(
            f"Сверка ролей · {stamp}\n"
            f"Хранение · откат {settings['undo_days']} дней, аудит {settings['audit_days']} дней, "
            f"приём отзывов {settings['feedback_days']} дней\n"
            "Очередь · " + (", ".join(f"{r['status']} {r['n']}" for r in queues) or "пусто"),
            ephemeral=True,
        )
