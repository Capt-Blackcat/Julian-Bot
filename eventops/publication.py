"""Persist publication receipts across gateway imports, retries and restarts."""

from datetime import UTC, datetime, timedelta

import aiohttp
import discord

from .domain import UserError, audit, fetch_one, require_event


class UnconfirmedPublication(Exception):
    """Discord may have created the event before the connection failed."""


def publication_trace():
    # discord.py retries certain 5xx and connection resets. Scheduled-event creation
    # has no idempotency key, so defer an uncertain POST to receipt recovery instead.
    trace = aiohttp.TraceConfig()

    def creates_event(params):
        return params.method == "POST" and params.url.path.endswith("/scheduled-events")

    async def on_end(session, context, params):
        if creates_event(params) and params.response.status >= 500:
            params.response.release()
            raise UnconfirmedPublication()

    async def on_exception(session, context, params):
        if creates_event(params) and isinstance(params.exception, (aiohttp.ClientError, OSError)):
            raise UnconfirmedPublication() from params.exception

    trace.on_request_end.append(on_end)
    trace.on_request_exception.append(on_exception)
    return trace


def reason(request):
    return f"Julian · событие #{request['event_id']} · {request['token']}"


async def recover_receipt(guild, request):
    """Only Discord's audit correlation may identify an event after a lost HTTP response."""
    after = datetime.fromtimestamp(request["created"] - 3, UTC)
    other_creations = set()
    if getattr(guild.me.guild_permissions, "view_audit_log", False):
        try:
            async for entry in guild.audit_logs(
                user=guild.me,
                after=after,
                action=discord.AuditLogAction.scheduled_event_create,
                limit=None,
            ):
                if entry.target is None:
                    continue
                if entry.reason == reason(request):
                    return entry.target.id
                other_creations.add(entry.target.id)
        except discord.Forbidden:
            pass
    if discord.utils.utcnow() < after + timedelta(minutes=3):
        raise UserError("Публикация ещё проверяется. Повторите подтверждение через три минуты.")
    # A successful complete list with no possible surviving creation permits a new request.
    # An unlinked bot-created event is never adopted merely because its name matches.
    for event in await guild.fetch_scheduled_events():
        if event.id in other_creations:
            continue
        if discord.utils.snowflake_time(event.id) >= after and event.creator_id in (
            None,
            guild.me.id,
        ):
            raise UserError(
                "Discord мог уже создать событие. Для сверки выдайте Julian право "
                "«Просмотр журнала аудита» и повторите подтверждение. Новый запрос не отправлен."
            )
    return None


async def link_receipt(db, request):
    eid, native_id = request["event_id"], request["native_id"]
    async with db.transaction() as conn:
        current = await require_event(conn, eid)
        live = await fetch_one(
            conn, "SELECT token FROM publication_requests WHERE event_id=?", (eid,)
        )
        if not live or live["token"] != request["token"]:
            if current["discord_id"] == native_id:
                return
            raise UserError("Состояние публикации изменилось. Откройте карточку события.")
        if (
            current["side"] != "MEM"
            or current["discord_id"] != request["previous_id"]
            or (
                current["state"] != "canceled"
                if request["previous_id"]
                else current["state"] not in ("draft", "planning", "ready")
            )
        ):
            raise UserError("Карточка изменилась во время публикации. Привязка требует сверки.")
        imported = await fetch_one(conn, "SELECT id FROM events WHERE discord_id=?", (native_id,))
        if imported and imported["id"] != eid:
            other = imported["id"]
            bare = await fetch_one(
                conn,
                "SELECT 1 FROM events e WHERE id=? AND archived=0 AND owner_id IS NULL "
                "AND EXISTS(SELECT 1 FROM audit WHERE event_id=e.id AND action='discord.import' "
                "AND json_extract(detail,'$.id')=?) "
                "AND NOT EXISTS(SELECT 1 FROM audit WHERE event_id=e.id AND "
                "(actor_id IS NOT NULL OR action NOT IN ('discord.import','discord.update'))) "
                "AND NOT EXISTS(SELECT 1 FROM tasks WHERE event_id=e.id) "
                "AND NOT EXISTS(SELECT 1 FROM event_closures WHERE event_id=e.id) "
                "AND NOT EXISTS(SELECT 1 FROM event_announcements WHERE event_id=e.id)",
                (other, native_id),
            )
            if not bare:
                raise UserError(
                    f"Событие Discord уже связано с карточкой #{other}, в которой есть "
                    "собственные данные. Проверьте обе карточки перед изменением привязки."
                )
            # Retain the import and its audit history without a second active calendar entry.
            await conn.execute("UPDATE events SET archived=1,discord_id=NULL WHERE id=?", (other,))
            await audit(
                conn, other, None, "discord.import_linked", {"discord_id": native_id, "card": eid}
            )
        previous = request["previous_id"]
        if previous is not None:
            await conn.execute("INSERT OR IGNORE INTO superseded_events VALUES(?)", (previous,))
        await conn.execute(
            "UPDATE events SET discord_id=?,state=?,starts=?,ends=?,open_end=? WHERE id=?",
            (
                native_id,
                "planning" if previous else current["state"],
                request["starts"],
                request["ends"],
                request["open_end"],
                eid,
            ),
        )
        detail = {"id": native_id}
        if previous is not None:
            detail["previous_discord_id"] = previous
        await audit(conn, eid, request["actor"], "event.announce", detail)
        if request["channel_id"] is not None:
            post = (request["channel_id"], request["role_id"])
            await conn.execute(
                "INSERT INTO event_announcements(native_id,event_id,channel_id,role_id)"
                " VALUES(?,?,?,?)",
                (native_id, eid, *post),
            )
            await conn.execute(
                "INSERT INTO announcement_defaults VALUES(1,?,?) ON CONFLICT(id) DO NOTHING", post
            )
        await conn.execute("DELETE FROM publication_requests WHERE token=?", (request["token"],))
