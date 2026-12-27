"""Native Discord subscriptions are authoritative; SQLite survives interrupted API calls."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from uuid import uuid4

import discord

from .access import unsafe_permissions
from .attendance import (
    Attendance,
    ask_attendance,
    freeze_roster,
    hold_canceled_subscriptions,
    mark_finished,
)
from .domain import (
    NATIVE_EVENT_FIELDS,
    UserError,
    audit,
    changed_event_details,
    clean,
    fetch_one,
    require_event,
)
from .publication import UnconfirmedPublication, link_receipt, reason, recover_receipt
from .reputation import admission_mode, decline, policy

log = logging.getLogger(__name__)
DISCORD_EVENT_TITLE_LIMIT = 100


def native_data(event, *, bot_id=None):
    start = int(event.start_time.timestamp())
    cover = getattr(event, "cover_image", None)
    return {
        "id": event.id,
        "title": event.name,
        "description": event.description or "",
        "starts": start,
        "ends": int(event.end_time.timestamp()) if event.end_time else start + 1,
        "status": event.status.name,
        "open_end": event.end_time is None,
        "native_channel_id": getattr(event, "channel_id", None),
        "native_location": getattr(event, "location", None),
        "native_cover": str(cover) if cover else None,
        "created_by_julian": bool(bot_id and getattr(event, "creator_id", None) == bot_id),
    }


def eligible(status, ends, now=None):
    return status in ("scheduled", "active") and (ends is None or ends > (now or time.time()))


def event_request_error(exc):
    if isinstance(exc, discord.NotFound):
        return UserError("Discord больше не находит событие или его канал.")
    if isinstance(exc, discord.Forbidden):
        return UserError(
            "Discord не дал Julian права на событие. Проверь права на события, "
            "а для голосового канала — доступ и подключение."
        )
    if 400 <= exc.status < 500:
        return UserError(f"Discord отклонил запрос: {exc.text[:500]}")
    return UserError("Discord не подтвердил операцию. Проверь список событий перед повтором.")


class RoleSync:
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.attendance = Attendance(self.db)
        self.lock = asyncio.Lock()
        self.initialized = False
        self.revision = 0
        self.requested = True
        self.last_success = None
        self.last_error = None

    def changed(self):
        # Called before waiting on the lock, so a running REST snapshot can detect races.
        self.revision += 1

    def role(self, guild):
        role = guild.get_role(self.bot.config.event_role_id)
        if not role or role.is_default() or role.managed:
            raise RuntimeError("EVENT_ROLE_ID должен указывать на обычную роль участника")
        if not guild.me.guild_permissions.manage_roles or role >= guild.me.top_role:
            raise RuntimeError(
                "Дайте боту право управлять ролями и поместите его роль выше роли участника."
            )
        if (
            role.id in getattr(self.bot, "protected_role_ids", ())
            or role.id == self.bot.config.organizer_role_id
            or unsafe_permissions(role.permissions)
        ):
            raise RuntimeError("Выберите отдельную роль участника без административных разрешений.")
        return role

    async def entitled(self, now, uid=None):
        async with self.db.lock:
            cfg, _ = await policy(self.db.conn)
            rows = await self.db.conn.execute_fetchall(
                """SELECT i.user_id,e.id AS event_id,0 AS hold FROM interests i
                   JOIN role_events n ON n.id=i.event_id
                   LEFT JOIN events e ON e.discord_id=n.id AND e.archived=0
                   WHERE n.status IN ('scheduled','active') AND (n.ends IS NULL OR n.ends>?)
                   AND (? IS NULL OR i.user_id=?)
                   UNION ALL
                   SELECT r.user_id,c.event_id,1 FROM roster r
                   JOIN event_closures c ON c.event_id=r.event_id
                   JOIN events e ON e.id=c.event_id AND e.discord_id IS NOT NULL
                   WHERE c.hold_until>? AND c.recorded_at IS NULL
                   AND (? IS NULL OR r.user_id=?)
                   UNION ALL
                   SELECT a.user_id,c.event_id,1 FROM attendance a
                   JOIN event_closures c ON c.event_id=a.event_id
                   JOIN events e ON e.id=c.event_id AND e.discord_id IS NOT NULL
                   WHERE c.hold_until>? AND a.status='present'
                   AND (? IS NULL OR a.user_id=?)
                   UNION ALL
                   SELECT h.user_id,e.id,1 FROM canceled_role_holds h
                   LEFT JOIN events e ON e.discord_id=h.native_id
                   WHERE h.until>? AND (? IS NULL OR h.user_id=?)""",
                (now, uid, uid, now, uid, uid, now, uid, uid, now, uid, uid),
            )
            eligible = set()
            for row in rows:
                user_id = row["user_id"]
                if user_id in eligible:
                    continue
                mode = await admission_mode(self.db.conn, user_id, row["event_id"], now, cfg)
                if mode in ("open", "warn") or row["hold"] and mode != "sanction":
                    eligible.add(user_id)
            return eligible

    async def apply_user(self, guild, user_id):
        if not self.bot.config.event_role_id:
            return
        role = self.role(guild)
        wanted = user_id in await self.entitled(int(time.time()), user_id)
        try:
            # A fresh member avoids stale role caches on rapid add/remove interactions.
            member = await guild.fetch_member(user_id)
            if member.bot:
                return
            has_role = any(r.id == role.id for r in member.roles)
            if wanted and not has_role:
                await member.add_roles(role, reason="Интересно: есть открытые подписки")
                return True
            elif not wanted and has_role:
                await member.remove_roles(role, reason="Интересно: открытых подписок больше нет")
        except discord.NotFound:
            # A departed member is harmless; subscriptions are re-read on their return.
            return

    async def add_player(self, event_id, member, actor):
        from .domain import entry_kind

        guild = member.guild
        if member.bot or guild.id != self.bot.config.guild_id:
            raise UserError("Выбери участника этого сервера.")
        async with self.lock:
            event = await self.bot.planner.event(event_id)
            if not event or entry_kind(event) != "event" or not event["discord_id"]:
                raise UserError("Нужно событие Discord в MEM.")
            nid = event["discord_id"]
            try:
                role = self.role(guild)
            except RuntimeError as exc:
                raise UserError(str(exc)) from exc
            native = await guild.fetch_scheduled_event(nid, with_counts=False)
            end = int(native.end_time.timestamp()) if native.end_time else None
            now = int(time.time())
            if native.status != discord.EventStatus.active or not eligible("active", end, now):
                raise UserError("Записать можно только во время события.")
            uid = member.id
            async with self.db.transaction() as conn:
                if not await fetch_one(
                    conn,
                    """SELECT 1 FROM events WHERE id=? AND discord_id=?
                    AND archived=0 AND state NOT IN ('done','canceled')
                    AND NOT EXISTS(SELECT 1 FROM event_closures WHERE event_id=events.id)""",
                    (event_id, nid),
                ):
                    raise UserError("Событие закрыто или уже начата проверка явки.")
                if await admission_mode(conn, uid, event_id, now) not in ("open", "warn"):
                    raise UserError("Участнику ограничен доступ к событию. Проверь допуск.")
                await conn.execute(
                    "INSERT OR REPLACE INTO role_events VALUES(?,'active',?)", (nid, end)
                )
                added = await conn.execute(
                    "INSERT OR IGNORE INTO interests VALUES(?,?,?)", (nid, uid, now)
                )
                if added.rowcount:
                    await conn.execute(
                        "INSERT OR IGNORE INTO late_entries VALUES(?,?,?,?)",
                        (event_id, nid, uid, now),
                    )
                    await audit(conn, event_id, actor, "event.join", {"user_id": uid})
                await conn.execute("INSERT OR IGNORE INTO live_roster VALUES(?,?)", (nid, uid))
                await conn.execute(
                    "DELETE FROM pending_declines WHERE native_id=? AND user_id=?", (nid, uid)
                )
            try:
                granted = await self.apply_user(guild, uid)
                if not granted and role not in (await guild.fetch_member(uid)).roles:
                    raise UserError("Запись сохранена, но роль не выдана. Проверь ограничения.")
            except discord.HTTPException as exc:
                self.failed(exc)
                raise UserError(
                    "Запись сохранена. Проверь права Джула на выдачу роли и повтори команду."
                ) from exc
            if added.rowcount or granted:
                await self.attendance.interested_notice(nid, uid, True)
            return bool(added.rowcount)

    async def delta(self, event, user_id, added):
        self.changed()
        async with self.lock:
            if not self.initialized:
                self.requested = True
                if added and event.status.name == "active":
                    await self.db.write(
                        "INSERT OR IGNORE INTO live_roster VALUES(?,?)", (event.id, user_id)
                    )
                return
            if await self.db.one("SELECT 1 FROM superseded_events WHERE discord_id=?", (event.id,)):
                return
            guild = self.bot.get_guild(self.bot.config.guild_id)
            if not guild:
                return
            end = int(event.end_time.timestamp()) if event.end_time else None
            if not eligible(event.status.name, end):
                self.requested = True
                return
            new_subscription = False
            async with self.db.transaction() as conn:
                await conn.execute(
                    "INSERT OR IGNORE INTO role_events VALUES(?,?,?)",
                    (event.id, event.status.name, end),
                )
                if added:
                    cur = await conn.execute(
                        "INSERT OR IGNORE INTO interests(event_id,user_id,joined_at) "
                        "SELECT id,?,unixepoch() FROM role_events WHERE id=? "
                        "AND status IN ('scheduled','active') AND (ends IS NULL OR ends>?)",
                        (user_id, event.id, int(time.time())),
                    )
                    new_subscription = bool(cur.rowcount)
                else:
                    await conn.execute(
                        "DELETE FROM late_entries WHERE native_id=? AND user_id=?",
                        (event.id, user_id),
                    )
                    joined = await fetch_one(
                        conn,
                        "SELECT joined_at FROM interests WHERE event_id=? AND user_id=?",
                        (event.id, user_id),
                    )
                    now = int(time.time())
                    starts = int(event.start_time.timestamp())
                    if joined and (event.status.name == "active" or now >= starts):
                        await conn.execute(
                            "INSERT OR IGNORE INTO live_roster VALUES(?,?)", (event.id, user_id)
                        )
                    await conn.execute(
                        "DELETE FROM interests WHERE event_id=? AND user_id=?", (event.id, user_id)
                    )
                    if (
                        joined
                        and joined["joined_at"]
                        and now - joined["joined_at"] > 300
                        and now < starts
                        and event.status.name == "scheduled"
                    ):
                        await conn.execute(
                            "INSERT OR REPLACE INTO pending_declines VALUES(?,?,?,?)",
                            (event.id, user_id, now, starts),
                        )
                if added:
                    await conn.execute(
                        "DELETE FROM pending_declines WHERE native_id=? AND user_id=?",
                        (event.id, user_id),
                    )
                    if event.status.name == "active":
                        await conn.execute(
                            "INSERT OR IGNORE INTO live_roster VALUES(?,?)", (event.id, user_id)
                        )
            try:
                granted = await self.apply_user(guild, user_id)
            except (discord.HTTPException, RuntimeError) as exc:
                self.failed(exc)
                granted = False
            if new_subscription:
                await self.attendance.interested_notice(event.id, user_id, granted)

    def failed(self, exc):
        self.last_error = str(exc)
        self.requested = True
        log.error("Role synchronization failed: %s", exc)

    async def event_changed(self, event, *, deleted=False, before=None):
        self.changed()
        async with self.lock:
            self.requested = True
            await self.store_event_change(event, deleted=deleted, offer_notice=True, before=before)

    async def capture_final_users(self, event):
        try:
            people = [(event.id, u.id) async for u in event.users(limit=None) if not u.bot]
        except (discord.NotFound, discord.Forbidden):
            return  # Discord may remove the users endpoint before the completion callback.
        async with self.db.transaction() as conn:
            await conn.executemany("INSERT OR IGNORE INTO live_roster VALUES(?,?)", people)

    async def store_event_change(
        self,
        event,
        *,
        deleted=False,
        candidates=None,
        ask=True,
        offer_notice=False,
        before=None,
    ):
        if await self.db.one("SELECT 1 FROM superseded_events WHERE discord_id=?", (event.id,)):
            return
        bot_id = getattr(getattr(self.bot, "user", None), "id", None)
        data = native_data(event, bot_id=bot_id)
        if deleted and data["status"] == "active":
            data["status"] = "completed"
        if deleted and data["status"] != "completed":
            data["status"] = "canceled"
        event_id = await self.bot.planner.sync_native(
            data,
            offer_notice=offer_notice,
            previous_native=native_data(before) if before else None,
        )
        now = int(time.time())
        end = int(event.end_time.timestamp()) if event.end_time else None
        is_open = not deleted and eligible(data["status"], end, now)
        if (
            event_id
            and data["status"] == "completed"
            and candidates is None
            and not await self.db.one("SELECT 1 FROM event_closures WHERE event_id=?", (event_id,))
        ):
            await self.capture_final_users(event)
        affected = await self.db.rows("SELECT user_id FROM interests WHERE event_id=?", (event.id,))
        if data["status"] == "active" and is_open:
            await self.db.write(
                "INSERT OR IGNORE INTO live_roster SELECT event_id,user_id FROM "
                "interests WHERE event_id=?",
                (event.id,),
            )
        if data["status"] == "canceled":
            await self.db.write("DELETE FROM live_roster WHERE native_id=?", (event.id,))
        if event_id and (
            data["status"] == "completed" or (data["status"] == "active" and not is_open)
        ):
            async with self.db.transaction() as conn:
                await freeze_roster(conn, event_id, event.id, now, candidates=candidates)
                if data["status"] == "completed":
                    await mark_finished(conn, event_id, now, ask=ask, feedback=True)
                else:
                    await ask_attendance(conn, event_id)
        async with self.db.transaction() as conn:
            await conn.execute(
                "INSERT OR REPLACE INTO role_events VALUES(?,?,?)",
                (event.id, data["status"], end),
            )
            if not is_open:
                if data["status"] == "canceled":
                    await hold_canceled_subscriptions(conn, event.id, event_id, now)
                await conn.execute("DELETE FROM interests WHERE event_id=?", (event.id,))
        if self.initialized and not is_open:
            guild = self.bot.get_guild(self.bot.config.guild_id)
            if guild:
                for item in affected:
                    try:
                        await self.apply_user(guild, item["user_id"])
                    except (discord.HTTPException, RuntimeError) as exc:
                        self.failed(exc)
        self.requested = True

    async def completion_plan(self, event_id):
        event = await self.bot.planner.event(event_id)
        if not event or event["state"] == "canceled":
            raise UserError("Нужно действующее или завершённое событие.")
        closure = await self.db.one(
            "SELECT recorded_at,closed_at FROM event_closures WHERE event_id=?",
            (event_id,),
        )
        if closure and closure["recorded_at"] is not None:
            raise UserError("Явка уже записана. Для правок открой /с плохие_дети.")
        if event["discord_id"] and event["state"] == "done" and not closure:
            async with self.db.transaction() as conn:
                now = int(time.time())
                await freeze_roster(conn, event_id, event["discord_id"], now)
                await mark_finished(conn, event_id, now, ask=True, feedback=True)
        if not event["discord_id"] or event["state"] == "done":
            event["unconfirmed_finish"] = bool(
                event["discord_id"] and (not closure or closure["closed_at"] is None)
            )
            return event, await self.attendance.roster(event_id), None
        try:
            guild = self.announcement_guild()
            native = await guild.fetch_scheduled_event(event["discord_id"], with_counts=False)
            if native.status == discord.EventStatus.completed:
                await self.store_event_change(native)
                return event, await self.attendance.roster(event_id), None
            if native.status != discord.EventStatus.active:
                raise UserError("Сначала запусти событие в Discord.")
            if closure:
                return event, await self.attendance.roster(event_id), native
            people = {user.id async for user in native.users(limit=None) if not user.bot}
            people.update(
                r["user_id"]
                for r in await self.db.rows(
                    "SELECT user_id FROM live_roster WHERE native_id=?", (native.id,)
                )
            )
        except discord.HTTPException as exc:
            raise event_request_error(exc) from exc
        async with self.db.lock:
            cfg, _ = await policy(self.db.conn)
            people = {
                uid
                for uid in people
                if await admission_mode(self.db.conn, uid, event_id, int(time.time()), cfg)
                in ("open", "warn")
            }
        return event, people, native

    async def preview_attendance(self, event_id):
        async with self.lock:
            event, candidates, _ = await self.completion_plan(event_id)
            return event, candidates

    async def complete_with_attendance(
        self, event_id, actor, expected, absent, additional, *, excused=(), bonuses=None
    ):
        async with self.lock:
            event, candidates, native = await self.completion_plan(event_id)
            if candidates != set(expected):
                raise UserError("Список записи изменился. Открой /с событие завершить ещё раз.")
            absent = set(absent)
            if not absent <= candidates or not set(excused) <= candidates or set(excused) & absent:
                raise UserError("В списке отсутствующих есть участник вне списка записи.")
            if bonuses:
                from .reputation import rules

                async with self.db.lock:
                    enabled = {r["key"] for r in await rules(self.db.conn, "distinction")}
                if any(rule not in enabled for rule, _ in bonuses.values()):
                    raise UserError("Одно из правил награды изменилось. Открой ведомость заново.")
            if native:
                # Save the last complete Discord snapshot before changing its status.
                # If the API response is lost, the gateway/recovery path can still freeze this list.
                async with self.db.transaction() as conn:
                    roster = await conn.execute_fetchall(
                        "SELECT 1 FROM event_closures WHERE event_id=?", (event_id,)
                    )
                    if not roster:
                        previous = dict(
                            await conn.execute_fetchall(
                                "SELECT user_id,joined_at FROM interests WHERE event_id=?",
                                (native.id,),
                            )
                        )
                        await conn.execute("DELETE FROM interests WHERE event_id=?", (native.id,))
                        await conn.executemany(
                            "INSERT INTO interests VALUES(?,?,?)",
                            [
                                (native.id, uid, previous.get(uid, int(time.time())))
                                for uid in candidates
                            ],
                        )
                try:
                    completed = await native.edit(
                        status=discord.EventStatus.completed,
                        reason=f"Завершение Julian #{event_id} ({actor})",
                    )
                except discord.HTTPException as exc:
                    self.requested = True
                    raise event_request_error(exc) from exc
                await self.store_event_change(completed, candidates=candidates, ask=True)
            elif not event["discord_id"] and event["state"] != "done":
                await self.bot.planner.edit_event(event_id, actor, state="done")
            result = await self.attendance.close(
                event_id,
                event["discord_id"],
                actor,
                candidates,
                absent,
                additional,
                excused=excused,
                bonuses=bonuses,
            )
            self.requested = True
            if native and self.initialized:
                for uid in absent | set(excused):
                    try:
                        await self.apply_user(self.announcement_guild(), uid)
                    except (discord.HTTPException, RuntimeError) as exc:
                        self.failed(exc)
            return result

    async def reconcile(self):
        async with self.lock:
            guild = self.bot.get_guild(self.bot.config.guild_id)
            if not guild or guild.unavailable:
                return False
            try:
                role = self.role(guild) if self.bot.config.event_role_id else None
                revision = self.revision
                ignored = {
                    row["discord_id"]
                    for row in await self.db.rows("SELECT * FROM superseded_events")
                }
                events = [e for e in await guild.fetch_scheduled_events() if e.id not in ignored]
                snapshots = []
                interests = []
                now = int(time.time())
                for event in events:
                    end = int(event.end_time.timestamp()) if event.end_time else None
                    snapshots.append((event.id, event.status.name, end))
                    if event.status.name == "completed" and not await self.db.one(
                        "SELECT 1 FROM event_closures c JOIN events e ON e.id=c.event_id "
                        "WHERE e.discord_id=?",
                        (event.id,),
                    ):
                        await self.capture_final_users(event)
                    if eligible(event.status.name, end, now):
                        # limit=None paginates past 100 subscribers.
                        async for user in event.users(limit=None):
                            if not user.bot:
                                interests.append((event.id, user.id))
                # Also find stale role holders after DB loss or events ending while offline.
                holders = set()
                if role:
                    async for member in guild.fetch_members(limit=None):
                        if any(r.id == role.id for r in member.roles) and not member.bot:
                            holders.add(member.id)
                if revision != self.revision:
                    self.requested = True
                    return False
                # Before replacing open subscriptions, preserve the last known list for roll call.
                event_ids = {}
                bot_id = getattr(getattr(self.bot, "user", None), "id", None)
                for event in events:
                    event_ids[event.id] = await self.bot.planner.sync_native(
                        native_data(event, bot_id=bot_id),
                        offer_notice=True,
                    )
                present = {e.id for e in events}
                known = await self.db.rows(
                    "SELECT e.id,e.discord_id,e.state,e.starts FROM events e WHERE "
                    "e.discord_id IS NOT NULL "
                    "AND (e.state NOT IN ('done','canceled') OR (e.state='done' AND EXISTS "
                    "(SELECT 1 FROM interests i WHERE i.event_id=e.discord_id)) OR "
                    "(e.state='done' AND NOT EXISTS "
                    "(SELECT 1 FROM event_closures c WHERE c.event_id=e.id AND "
                    "c.closed_at IS NOT NULL) AND (EXISTS (SELECT 1 FROM live_roster l "
                    "WHERE l.native_id=e.discord_id) OR NOT EXISTS (SELECT 1 FROM "
                    "event_closures x WHERE x.event_id=e.id)))) AND e.archived=0"
                )
                missing = [item for item in known if item["discord_id"] not in present]
                async with self.db.transaction() as conn:
                    for native_id, status, end in snapshots:
                        event_id = event_ids[native_id]
                        if status == "canceled":
                            await hold_canceled_subscriptions(conn, native_id, event_id, now)
                        if event_id and (
                            status == "completed"
                            or (status == "active" and not eligible(status, end, now))
                        ):
                            await freeze_roster(conn, event_id, native_id, now)
                            if status == "completed":
                                await mark_finished(conn, event_id, now, ask=True, feedback=True)
                            else:
                                await ask_attendance(conn, event_id)
                    for item in missing:
                        if item["state"] not in ("live", "done") and (
                            not item["starts"] or item["starts"] > now
                        ):
                            await hold_canceled_subscriptions(
                                conn, item["discord_id"], item["id"], now
                            )
                        await freeze_roster(conn, item["id"], item["discord_id"], now)
                        if item["state"] in ("live", "done") or (
                            item["starts"] and item["starts"] <= now
                        ):
                            await mark_finished(conn, item["id"], now, ask=True, feedback=True)
                # No open-role state is replaced until all authoritative REST reads succeed.
                async with self.db.transaction() as conn:
                    old = {
                        (r[0], r[1]): r[2]
                        for r in await conn.execute_fetchall(
                            "SELECT event_id,user_id,joined_at FROM interests"
                        )
                    }
                    await conn.executemany(
                        "INSERT OR IGNORE INTO live_roster SELECT event_id,user_id FROM "
                        "interests WHERE event_id=?",
                        [
                            (nid,)
                            for nid, status, end in snapshots
                            if status == "active" and eligible(status, end, now)
                        ],
                    )
                    await conn.execute("DELETE FROM interests")
                    await conn.execute("DELETE FROM role_events")
                    await conn.executemany("INSERT INTO role_events VALUES(?,?,?)", snapshots)
                    await conn.execute(
                        """INSERT OR IGNORE INTO interests
                        SELECT l.native_id,l.user_id,l.joined_at FROM late_entries l
                        JOIN events e ON e.id=l.event_id AND e.discord_id=l.native_id
                        JOIN role_events n ON n.id=l.native_id
                        WHERE n.status='active' AND (n.ends IS NULL OR n.ends>?)
                        AND e.archived=0 AND e.state NOT IN ('done','canceled')""",
                        (now,),
                    )
                    await conn.executemany(
                        "INSERT OR IGNORE INTO interests VALUES(?,?,?)",
                        [(eid, uid, old.get((eid, uid), now)) for eid, uid in interests],
                    )
                    await conn.execute(
                        "INSERT OR IGNORE INTO live_roster SELECT event_id,user_id FROM "
                        "interests JOIN role_events ON role_events.id=event_id WHERE "
                        "status='active'"
                    )
                    for item in missing:
                        if item["state"] != "done":
                            await conn.execute(
                                "UPDATE events SET state='done' WHERE id=?", (item["id"],)
                            )
                            await audit(
                                conn,
                                item["id"],
                                None,
                                "discord.unavailable",
                                {"reason": "Завершено или удалено, пока бот был офлайн"},
                            )
                self.initialized = True
                self.requested = False
                failed = False
                desired = await self.entitled(now) if role else set()
                for user_id in holders ^ desired:
                    try:
                        granted = await self.apply_user(guild, user_id)
                        if granted:
                            pending = await self.db.one(
                                "SELECT i.event_id FROM interests i JOIN role_events e "
                                "ON e.id=i.event_id WHERE i.user_id=? "
                                "AND e.status IN ('scheduled','active') "
                                "AND (e.ends IS NULL OR e.ends>?) ORDER BY i.event_id LIMIT 1",
                                (user_id, now),
                            )
                            if pending:
                                await self.attendance.interested_notice(
                                    pending["event_id"], user_id, True
                                )
                    except (discord.HTTPException, RuntimeError) as exc:
                        self.failed(exc)
                        failed = True
                if not failed:
                    self.last_success = int(time.time())
                    self.last_error = None
                return not failed
            except (discord.HTTPException, RuntimeError) as exc:
                self.failed(exc)
                return False

    def announcement_guild(self):
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if not guild or guild.unavailable:
            raise UserError("Julian пока не видит сервер. Попробуй ещё раз после подключения.")
        return guild

    async def edit_calendar_event(self, event_id, actor, *, notify=True, **changes):
        async with self.lock:
            event = await self.bot.planner.event(event_id)
            if not event:
                raise UserError("Событие не найдено или архивировано.")
            if (
                not event["discord_id"]
                or event["state"] == "canceled"
                or not set(changes).intersection(NATIVE_EVENT_FIELDS)
            ):
                await self.bot.planner.edit_event(event_id, actor, **changes)
                return

            guild = self.announcement_guild()
            try:
                native = await guild.fetch_scheduled_event(event["discord_id"], with_counts=False)
                original = native_data(native)
                fields = changed_event_details(original, changes)
                patch = {}
                if "title" in fields:
                    patch["name"] = clean(fields["title"], DISCORD_EVENT_TITLE_LIMIT, "Название")
                if "description" in fields:
                    patch["description"] = fields["description"] or None
                if "starts" in fields:
                    if fields["starts"] is None:
                        raise UserError("У опубликованного события Discord должно быть начало.")
                    if native.status != discord.EventStatus.scheduled:
                        raise UserError("Уже нельзя перенести начало запущенного события.")
                    if fields["starts"] <= time.time():
                        raise UserError("Новое начало события Discord должно быть в будущем.")
                    patch["start_time"] = datetime.fromtimestamp(fields["starts"], UTC)
                old_end = None if original["open_end"] else original["ends"]
                end = (
                    None
                    if fields.get("open_end", original["open_end"])
                    else fields.get("ends", original["ends"])
                )
                if end != old_end:
                    if end is None and native.entity_type == discord.EntityType.external:
                        raise UserError("Для внешнего события Discord нужен конец.")
                    patch["end_time"] = (
                        datetime.fromtimestamp(end, UTC) if end is not None else None
                    )
                if patch:
                    if native.status in (
                        discord.EventStatus.completed,
                        discord.EventStatus.canceled,
                    ):
                        raise UserError("Событие в Discord уже закрыто.")
                    native = await native.edit(
                        **patch, reason=f"Изменение события #{event_id}; организатор {actor}"
                    )
            except discord.HTTPException as exc:
                if exc.status >= 500:
                    self.requested = True
                raise event_request_error(exc) from exc
            await self.bot.planner.sync_native(native_data(native), actor=actor, notify=notify)
            if patch:
                self.requested = True

    def publication_options(self, event, location, channel_id):
        if event["side"] != "MEM" or event.get("mem_meeting"):
            raise UserError("Публикация в Discord доступна для событий групп MEM.")
        if channel_id is not None and location is not None:
            raise UserError("Выбери голосовой канал или внешнее место.")
        if location is not None:
            location = clean(location, 100, "Место или ссылка")
        replaced_id = event["discord_id"] if event["state"] == "canceled" else None
        if event["discord_id"] and replaced_id is None:
            raise UserError("Это событие уже связано с нативным событием Discord.")
        if replaced_id is None and event["state"] not in ("draft", "planning", "ready"):
            raise UserError("Для анонса выбери «В планах» или «В работе».")
        if event["starts"] is None:
            raise UserError("Для анонса укажи дату и время начала в команде или карточке события.")
        if event["starts"] <= time.time():
            raise UserError("Для анонса начало должно быть в будущем.")
        title = clean(event["title"], DISCORD_EVENT_TITLE_LIMIT, "Название события Discord")
        if channel_id is None and location is None:
            raise UserError("В /с событие анонсировать выбери голосовой канал.")
        end = None if event["open_end"] else event["ends"]
        if location is not None and end is None:
            raise UserError("У внешнего события должно быть окончание. Укажи его в событии.")
        end_time = datetime.fromtimestamp(end, UTC) if end is not None else None
        guild = self.announcement_guild()
        if channel_id is not None:
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                raise UserError("Голосовой канал недоступен. Выбери другой канал для публикации.")
            venue = {
                "channel": channel,
                "entity_type": discord.EntityType.stage_instance
                if isinstance(channel, discord.StageChannel)
                else discord.EntityType.voice,
            }
        else:
            venue = {"location": location, "entity_type": discord.EntityType.external}
        options = dict(
            name=title,
            start_time=datetime.fromtimestamp(event["starts"], UTC),
            end_time=end_time,
            privacy_level=discord.PrivacyLevel.guild_only,
            **venue,
        )
        if event["description"]:
            options["description"] = event["description"]
        return guild, options, replaced_id

    async def resolve_publication(self, event_id):
        """Read a pending receipt under the publication lock, without creating an event."""
        async with self.lock:
            return await self.resolve_pending(event_id)

    async def resolve_pending(self, event_id):
        prior = await self.db.one(
            "SELECT * FROM publication_requests WHERE event_id=?", (event_id,)
        )
        if prior is None:
            return None
        native_id = prior["native_id"]
        if native_id is None:
            if not prior["uncertain"]:
                raise UserError("Публикация уже выполняется. Дождитесь результата.")
            native_id = await recover_receipt(self.announcement_guild(), prior)
        if native_id:
            await self.db.write(
                "UPDATE publication_requests SET native_id=? WHERE token=?",
                (native_id, prior["token"]),
            )
            await link_receipt(self.db, prior | {"native_id": native_id})
            self.requested = True
            return native_id
        await self.db.write(
            "DELETE FROM publication_requests WHERE token=? AND native_id IS NULL",
            (prior["token"],),
        )
        return None

    async def announce(
        self,
        event_id,
        location,
        actor,
        *,
        channel_id=None,
        image=None,
        post=None,
        expected=None,
        scheduled_start=None,
    ):
        async with self.lock:
            recovered = await self.resolve_pending(event_id)
            if recovered is not None:
                return recovered
            async with self.db.transaction() as conn:
                event = await require_event(conn, event_id)
                if expected and any(event[key] != value for key, value in expected.items()):
                    raise UserError("Событие изменилось. Проверьте карточку и повторите команду.")
                schedule = (
                    event
                    if scheduled_start is None
                    else event
                    | {"starts": scheduled_start, "ends": scheduled_start + 1, "open_end": 1}
                )
                guild, options, replaced_id = self.publication_options(
                    schedule, location, channel_id
                )
                token = uuid4().hex
                claim = await conn.execute(
                    "INSERT INTO publication_requests(event_id,token,actor,previous_id,"
                    "title,starts,ends,open_end,channel_id,role_id) VALUES(?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(event_id) DO NOTHING",
                    (
                        event_id,
                        token,
                        actor,
                        replaced_id,
                        schedule["title"],
                        schedule["starts"],
                        schedule["ends"],
                        schedule["open_end"],
                        *(post or (None, None)),
                    ),
                )
                if not claim.rowcount:
                    raise UserError("Публикация уже выполняется. Дождитесь результата.")
                request = await fetch_one(
                    conn, "SELECT * FROM publication_requests WHERE token=?", (token,)
                )
            options["reason"] = reason(request)
            if image is not None:
                options["image"] = image
            try:
                native = await guild.create_scheduled_event(**options)
            except ValueError as exc:
                await self.db.write("DELETE FROM publication_requests WHERE token=?", (token,))
                if image is not None:
                    raise UserError("Для обложки нужен файл PNG, JPEG, GIF или WebP.") from exc
                raise
            except discord.HTTPException as exc:
                if 400 <= exc.status < 500:
                    await self.db.write("DELETE FROM publication_requests WHERE token=?", (token,))
                else:
                    await self.db.write(
                        "UPDATE publication_requests SET uncertain=1 WHERE token=?", (token,)
                    )
                raise event_request_error(exc) from exc
            except (OSError, UnconfirmedPublication) as exc:
                await self.db.write(
                    "UPDATE publication_requests SET uncertain=1 WHERE token=?", (token,)
                )
                raise UserError(
                    "Ответ Discord потерян. Откройте предпросмотр заново для сверки публикации."
                ) from exc
            await self.db.write(
                "UPDATE publication_requests SET native_id=? WHERE token=?", (native.id, token)
            )
            await link_receipt(self.db, request | {"native_id": native.id})
            self.requested = True
            await self.bot.planner.sync_native(native_data(native))
            return native.id

    async def cancel_event(self, event_id, actor):
        async with self.lock:
            event = await self.bot.planner.event(event_id)
            if not event:
                raise UserError("Событие не найдено или уже в архиве.")
            if event["state"] == "canceled":
                return
            if event["discord_id"]:
                guild = self.announcement_guild()
                try:
                    native = await guild.fetch_scheduled_event(
                        event["discord_id"], with_counts=False
                    )
                    if native.status == discord.EventStatus.active:
                        raise UserError("Событие уже началось. Заверши его в «Событиях» Discord.")
                    if native.status == discord.EventStatus.completed:
                        raise UserError("Событие уже завершено в Discord.")
                    if native.status == discord.EventStatus.scheduled:
                        await native.edit(
                            status=discord.EventStatus.canceled,
                            reason=f"Отмена события Julian #{event_id} ({actor})",
                        )
                except discord.NotFound:
                    pass
                except discord.HTTPException as exc:
                    raise event_request_error(exc) from exc
                self.requested = True
            await self.bot.planner.cancel_event(event_id, actor)

    async def start_due(self, *, now=None):
        """Refresh Discord status before every attempted scheduled → active transition."""
        now = int(time.time()) if now is None else now
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if not guild or guild.unavailable:
            return
        async with self.lock:
            due = await self.db.rows(
                "SELECT e.id,e.discord_id,e.starts FROM events e LEFT JOIN native_starts s "
                "ON s.native_id=e.discord_id AND s.scheduled_for=e.starts "
                "WHERE e.archived=0 AND e.discord_id IS NOT NULL AND e.starts<=? "
                "AND e.state IN ('draft','planning','ready') AND (s.native_id IS NULL "
                "OR (s.outcome='retry' AND s.retry_at<=? AND s.attempts<4)) "
                "ORDER BY e.starts DESC,e.id LIMIT 20",
                (now, now),
            )
            for row in due:
                native_id, starts = row["discord_id"], row["starts"]
                outcome = "late"
                if starts >= now - 900:
                    try:
                        native = await guild.fetch_scheduled_event(native_id, with_counts=False)
                        if (
                            native.status == discord.EventStatus.scheduled
                            and native.entity_type
                            in (discord.EntityType.voice, discord.EntityType.stage_instance)
                            and int(native.start_time.timestamp()) == starts
                        ):
                            native = await native.edit(
                                status=discord.EventStatus.active,
                                reason="Запланированное начало Julian",
                            )
                            outcome = "started"
                        else:
                            outcome = native.status.name
                        await self.store_event_change(native)
                    except discord.NotFound:
                        outcome = "missing"
                    except discord.Forbidden:
                        outcome = "forbidden"
                    except (discord.HTTPException, OSError, TimeoutError):
                        # A lost response is resolved by reading the remote event on the retry.
                        outcome = "retry"
                await self.db.write(
                    "INSERT INTO native_starts(native_id,scheduled_for,outcome,retry_at,attempts) "
                    "VALUES(?,?,?,?,1) ON CONFLICT(native_id) DO UPDATE SET "
                    "attempts=CASE WHEN scheduled_for=excluded.scheduled_for "
                    "THEN attempts+1 ELSE 1 END,"
                    "scheduled_for=excluded.scheduled_for,outcome=excluded.outcome,retry_at=excluded.retry_at",
                    (native_id, starts, outcome, now + 60),
                )

    async def settle_declines(self, guild, now):
        # Discord also emits removals when it tears down an event. Wait for lifecycle updates.
        pending = await self.db.rows("SELECT * FROM pending_declines WHERE removed<=?", (now - 60,))
        from .access import verified_member

        snapshots = {}
        for row in pending:
            nid, uid = row["native_id"], row["user_id"]
            if nid not in snapshots:
                try:
                    native = await guild.fetch_scheduled_event(nid, with_counts=False)
                    snapshots[nid] = (native.status.name, int(native.start_time.timestamp()))
                except discord.NotFound:
                    snapshots[nid] = None
                except discord.HTTPException:
                    continue
            try:
                member = await verified_member(guild, uid)
            except discord.HTTPException:
                continue
            async with self.db.transaction() as conn:
                taken = await conn.execute(
                    "DELETE FROM pending_declines WHERE native_id=? AND user_id=? AND removed=?",
                    (nid, uid, row["removed"]),
                )
                if (
                    not taken.rowcount
                    or not member
                    or snapshots[nid]
                    not in (("scheduled", row["starts"]), ("active", row["starts"]))
                ):
                    continue
                linked = await fetch_one(
                    conn,
                    """SELECT id FROM events WHERE discord_id=? AND archived=0 AND state
                NOT IN ('canceled','done') AND starts=?
                  AND NOT EXISTS(SELECT 1 FROM interests WHERE event_id=? AND user_id=?)
                  AND NOT EXISTS(SELECT 1 FROM superseded_events WHERE discord_id=?)""",
                    (nid, row["starts"], nid, uid, nid),
                )
                if linked and await admission_mode(conn, uid, linked["id"], row["removed"]) in (
                    "open",
                    "warn",
                ):
                    await decline(conn, linked["id"], uid, row["starts"], row["removed"])

    async def expire(self):
        """Honor explicit end times even if a Discord event is left in Active status."""
        if not self.initialized:
            return
        async with self.lock:
            now = int(time.time())
            guild = self.bot.get_guild(self.bot.config.guild_id)
            if guild:
                await self.settle_declines(guild, now)
            rows = await self.db.rows(
                "SELECT DISTINCT i.user_id FROM interests i JOIN role_events e ON i.event_id=e.id "
                "WHERE e.ends IS NOT NULL AND e.ends<=?",
                (now,),
            )
            async with self.db.transaction() as conn:
                events = await conn.execute_fetchall(
                    "SELECT p.id,e.id AS native_id FROM role_events e "
                    "JOIN events p ON p.discord_id=e.id LEFT JOIN event_closures c "
                    "ON c.event_id=p.id WHERE e.status='active' AND e.ends<=? "
                    "AND c.event_id IS NULL",
                    (now,),
                )
                for event in events:
                    await freeze_roster(conn, event["id"], event["native_id"], now)
                    await ask_attendance(conn, event["id"])
            if not rows:
                return
            await self.db.write(
                "DELETE FROM interests WHERE event_id IN "
                "(SELECT id FROM role_events WHERE ends IS NOT NULL AND ends<=?)",
                (int(time.time()),),
            )
            guild = self.bot.get_guild(self.bot.config.guild_id)
            if guild:
                for row in rows:
                    try:
                        await self.apply_user(guild, row["user_id"])
                    except (discord.HTTPException, RuntimeError) as exc:
                        self.failed(exc)
