"""Deliver committed operations to the configured private Discord channel."""

import time

import discord

from .access import staff_channel


async def flush(bot):
    guild = bot.get_guild(bot.config.guild_id)
    if not guild or guild.unavailable:
        return
    now = int(time.time())
    rows = await bot.db.rows(
        "SELECT q.*,i.journal_channel FROM journal_outbox q CROSS JOIN instance i "
        "WHERE i.id=1 AND q.status='queued' AND q.retry_at<=? ORDER BY q.id LIMIT 30",
        (now,),
    )
    for row in rows:
        key = row["id"]
        if row["journal_channel"] != row["channel_id"]:
            await bot.db.write("DELETE FROM journal_outbox WHERE id=?", (key,))
            continue
        ch = guild.get_channel(row["channel_id"])
        if not staff_channel(guild, ch) or not ch.permissions_for(guild.me).send_messages:
            await bot.db.write("UPDATE journal_outbox SET retry_at=? WHERE id=?", (now + 300, key))
            continue
        async with bot.db.transaction() as conn:
            claim = await conn.execute(
                "UPDATE journal_outbox SET status='sending' WHERE id=? AND status='queued' "
                "AND channel_id=(SELECT journal_channel FROM instance WHERE id=1)",
                (key,),
            )
            if not claim.rowcount:
                continue
        actor = f"<@{row['actor_id']}>" if row["actor_id"] else "Julian / Discord"
        from .recovery import RESTORABLE
        from .ui import AUDIT_ACTIONS

        label = AUDIT_ACTIONS.get(row["operation"], row["operation"])
        body = (
            f"<t:{row['created']}:f> · {actor}\n**{label}** · "
            f"{row['object_type']} #{row['object_id']}"
        )
        if row["fields"]:
            body += " · " + row["fields"]
        if row["operation"] in RESTORABLE:
            body += f"\nДля отката · /с сервис откат · действие {row['undo_id']}"
        try:
            await ch.send(body, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.NotFound):
            await bot.db.write(
                "UPDATE journal_outbox SET status='queued',retry_at=? WHERE id=?", (now + 300, key)
            )
        except (discord.HTTPException, TimeoutError, OSError):
            from .failures import annotate

            async with bot.db.transaction() as conn:
                await conn.execute(
                    "UPDATE journal_outbox SET status='uncertain' WHERE id=?", (key,)
                )
                await annotate(conn, "journal_outbox", [key], body)
        else:
            await bot.db.write("DELETE FROM journal_outbox WHERE id=?", (key,))
