"""Authenticated permanent removal of an event or a task tree."""

import json
import logging
import time

import discord
from discord import app_commands

from .attendance import recompute
from .domain import UserError, entry_kind, fetch_one, record_change
from .ui import consume_confirmation, error_reply, escaped

log = logging.getLogger(__name__)


async def deletion_plan(conn, kind, object_id):
    if kind == "task":
        row = await fetch_one(conn, "SELECT id,title FROM tasks WHERE id=?", (object_id,))
        if not row:
            raise UserError("Задача не найдена.")
        tasks = await conn.execute_fetchall(
            "WITH RECURSIVE tree(id) AS (SELECT ? UNION SELECT t.id FROM tasks t JOIN tree "
            "ON t.parent_id=tree.id) SELECT id FROM tree ORDER BY id",
            (object_id,),
        )
        return row["title"], tuple(r[0] for r in tasks), ()
    row = await fetch_one(
        conn,
        "SELECT e.title,e.project,e.mem_meeting,e.discord_id,g.side FROM events e "
        "JOIN event_groups eg "
        "ON eg.event_id=e.id JOIN groups g ON g.id=eg.group_id WHERE e.id=? AND e.id>0 LIMIT 1",
        (object_id,),
    )
    if not row or entry_kind(row) != kind:
        raise UserError("Карточка выбранного типа не найдена.")
    if await fetch_one(conn, "SELECT 1 FROM publication_requests WHERE event_id=?", (object_id,)):
        raise UserError("У карточки есть незавершённая публикация. Сначала сверь анонс.")
    tasks = await conn.execute_fetchall(
        "SELECT id FROM tasks WHERE event_id=? ORDER BY id", (object_id,)
    )
    natives = await conn.execute_fetchall(
        "SELECT native_id FROM event_announcements WHERE event_id=? "
        "UNION SELECT discord_id FROM events WHERE id=? AND discord_id IS NOT NULL",
        (object_id, object_id),
    )
    return row["title"], tuple(r[0] for r in tasks), tuple(r[0] for r in natives)


async def remove_task_tree(conn, tasks):
    ids = json.dumps(tasks)
    selected = "SELECT value FROM json_each(?)"
    await conn.execute(f"UPDATE tasks SET depends_on=NULL WHERE depends_on IN ({selected})", (ids,))
    await conn.execute(f"UPDATE tasks SET parent_id=NULL WHERE parent_id IN ({selected})", (ids,))
    await conn.execute(
        f"DELETE FROM related_tasks WHERE first_id IN ({selected}) OR second_id IN ({selected})",
        (ids, ids),
    )
    for table in ("task_links", "audit"):
        await conn.execute(f"DELETE FROM {table} WHERE task_id IN ({selected})", (ids,))
    await conn.execute(
        f"DELETE FROM changes WHERE object_type='task' AND object_id IN ({selected})", (ids,)
    )
    for table in ("adm_notices", "reminder_deliveries"):
        condition = "kind='task'" if table == "adm_notices" else "kind GLOB 'task_deadline*'"
        await conn.execute(
            f"DELETE FROM {table} WHERE {condition} AND subject_id IN ({selected})", (ids,)
        )
    await conn.execute(
        "UPDATE deliveries SET status='skipped',data='{}' WHERE "
        "((json_extract(data,'$.source')='adm_notice' AND json_extract(data,'$.kind')='task') "
        "OR json_extract(data,'$.source')='task') "
        f"AND json_extract(data,'$.id') IN ({selected})",
        (ids,),
    )
    await conn.execute(f"DELETE FROM tasks WHERE id IN ({selected})", (ids,))


async def remove_event(conn, event_id, natives):
    affected = await conn.execute_fetchall(
        "SELECT user_id FROM attendance WHERE event_id=? UNION "
        "SELECT user_id FROM reputation_actions WHERE event_id=?",
        (event_id, event_id),
    )
    await conn.execute(
        "UPDATE jobs SET status='skipped',data='{}' WHERE "
        "(kind IN ('review_post','review_log') AND subject_id IN "
        "(SELECT id FROM feedback WHERE event_id=?)) OR "
        "(kind IN ('review_setup','review_dm','roll_call','roll_call_dm','attendance_dm',"
        "'event_edited','event_cancelled') AND subject_id=?)",
        (event_id, event_id),
    )
    for table in (
        "feedback",
        "roster",
        "attendance",
        "event_closures",
        "feedback_config",
        "contribution_origins",
        "stat_corrections",
        "contribution_grants",
        "reputation_actions",
        "meeting_proposals",
        "meeting_invitees",
        "meeting_answers",
        "meeting_sessions",
        "event_announcements",
        "audit",
    ):
        await conn.execute(f"DELETE FROM {table} WHERE event_id=?", (event_id,))
    await conn.execute("DELETE FROM adm_notices WHERE kind='event' AND subject_id=?", (event_id,))
    await conn.execute(
        "DELETE FROM reminder_deliveries WHERE subject_id=? AND "
        "(kind GLOB 'internal*' OR kind GLOB 'event_deadline*')",
        (event_id,),
    )
    await conn.execute(
        "UPDATE deliveries SET status='skipped',data='{}' WHERE json_extract(data,'$.id')=? "
        "AND (json_extract(data,'$.source') IN ('event','meeting') OR "
        "(json_extract(data,'$.source')='adm_notice' AND json_extract(data,'$.kind')='event'))",
        (event_id,),
    )
    for native in natives:
        await conn.execute("INSERT OR IGNORE INTO superseded_events VALUES(?)", (native,))
        await conn.execute("INSERT OR IGNORE INTO native_purges(native_id) VALUES(?)", (native,))
        await conn.execute("DELETE FROM interests WHERE event_id=?", (native,))
        await conn.execute("DELETE FROM muted_event_reminders WHERE native_id=?", (native,))
        await conn.execute("DELETE FROM role_events WHERE id=?", (native,))
        await conn.execute("DELETE FROM native_starts WHERE native_id=?", (native,))
        await conn.execute(
            "DELETE FROM reminder_deliveries WHERE subject_id=? AND kind GLOB 'discord*'", (native,)
        )
        await conn.execute(
            "UPDATE jobs SET status='skipped',data='{}' WHERE kind='interest_dm' AND subject_id=?",
            (native,),
        )
    await conn.execute(
        "DELETE FROM changes WHERE (object_type='event' AND object_id=?) "
        "OR json_extract(detail,'$.event_id')=?",
        (event_id, event_id),
    )
    await conn.execute("DELETE FROM events WHERE id=?", (event_id,))
    now = int(time.time())
    for user in affected:
        await recompute(conn, user["user_id"], now)


async def purge(bot, kind, object_id, actor, expected):
    async with bot.roles.lock, bot.db.transaction() as conn:
        plan = await deletion_plan(conn, kind, object_id)
        if plan != expected:
            raise UserError("Карточка или её задачи изменились. Открой предпросмотр заново.")
        _, tasks, natives = plan
        await remove_task_tree(conn, tasks)
        if kind != "task":
            await remove_event(conn, object_id, natives)
        await record_change(
            conn,
            actor,
            "delete",
            f"{kind}.purge",
            "task" if kind == "task" else "event",
            object_id,
            {"tasks": len(tasks), "discord_events": len(natives)},
        )
    bot.roles.requested = True
    return len(natives)


async def process_native_purges(bot):
    guild = bot.get_guild(bot.config.guild_id)
    if not guild or guild.unavailable:
        return
    async with bot.roles.lock:
        rows = await bot.db.rows(
            "SELECT native_id FROM native_purges WHERE retry_at<=unixepoch() "
            "ORDER BY retry_at,native_id LIMIT 10"
        )
        for row in rows:
            native = row["native_id"]
            try:
                event = await guild.fetch_scheduled_event(native, with_counts=False)
                await event.delete()
            except discord.NotFound:
                pass
            except (discord.HTTPException, OSError) as exc:
                log.warning("Could not delete Discord event %s: %s", native, exc)
                await bot.db.write(
                    "UPDATE native_purges SET retry_at=unixepoch()+300 WHERE native_id=?", (native,)
                )
                continue
            await bot.db.write("DELETE FROM native_purges WHERE native_id=?", (native,))


NAMES = {"event": "Событие", "meet": "Мит", "task": "Задача"}


class PurgeConfirmation(discord.ui.View):
    def __init__(self, bot, actor, kind, object_id, plan):
        super().__init__(timeout=120)
        self.bot, self.actor, self.kind, self.object_id, self.plan = (
            bot,
            actor,
            kind,
            object_id,
            plan,
        )

    @discord.ui.button(label="Удалить без восстановления", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        from .role_guard import authorize

        if interaction.user.id != self.actor:
            raise UserError("Открой свой предпросмотр.")
        await authorize(self.bot, interaction, fresh=True)
        if not await consume_confirmation(self, interaction):
            return
        native_count = await purge(self.bot, self.kind, self.object_id, self.actor, self.plan)
        note = "\nУдаление карточек Discord поставлено в очередь." if native_count else ""
        await interaction.edit_original_response(
            content=f"Удаление из Julian выполнено · {NAMES[self.kind]} #{self.object_id}.{note}",
            embed=None,
            view=None,
        )

    async def on_error(self, interaction, error, item):
        await error_reply(interaction, error)


def install_purge(bot, service):
    @service.command(name="стереть", description="Удалить полностью")
    @app_commands.describe(тип="Тип карточки", номер="Номер карточки")
    @app_commands.choices(
        тип=[app_commands.Choice(name=label, value=key) for key, label in NAMES.items()]
    )
    async def erase(interaction: discord.Interaction, тип: str, номер: int):
        from .role_guard import authorize

        await authorize(bot, interaction)
        if тип not in NAMES:
            raise UserError("Выбери тип карточки.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with bot.db.transaction() as conn:
            plan = await deletion_plan(conn, тип, номер)
        title, tasks, natives = plan
        description = (
            f"**{NAMES[тип]} #{номер} · {escaped(title)}**\n"
            f"Задач к удалению · {len(tasks)}. Связи с ними будут сняты.\n"
            "Удаление через Julian необратимо."
        )
        if тип != "task":
            description += "\nЯвка, отзывы и вклад по карточке будут удалены из базы."
        if natives:
            description += f"\nКарточек Discord к удалению · {len(natives)}."
        await interaction.followup.send(
            embed=discord.Embed(title="Удалить полностью?", description=description),
            view=PurgeConfirmation(bot, interaction.user.id, тип, номер, plan),
            ephemeral=True,
        )

    return erase
