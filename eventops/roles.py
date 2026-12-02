"""Native Discord subscriptions are authoritative; SQLite survives interrupted API calls."""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime

import discord

from .access import unsafe_permissions
from .attendance import Attendance, ask_attendance, freeze_roster, mark_finished
from .domain import (
    NATIVE_EVENT_FIELDS,
    UserError,
    audit,
    changed_event_details,
    clean,
    require_event,
)

log = logging.getLogger(__name__)
DISCORD_EVENT_TITLE_LIMIT = 100


def native_data(event):
    start = int(event.start_time.timestamp())
    return {
        "id": event.id,
        "title": event.name,
        "description": event.description or "",
        "starts": start,
        "ends": int(event.end_time.timestamp()) if event.end_time else start + 1,
        "status": event.status.name,
        "open_end": event.end_time is None,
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
            raise RuntimeError("EVENT_ROLE_ID должен указывать на обычную роль Ивентовый")
        if not guild.me.guild_permissions.manage_roles or role >= guild.me.top_role:
            raise RuntimeError("Нужно Управлять ролями; роль бота должна быть выше Ивентовый")
        if role.id == self.bot.config.organizer_role_id or unsafe_permissions(role.permissions):
            raise RuntimeError("Ивентовый не должна выдавать Администратор или Управлять ролями")
        return role

    async def apply_user(self, guild, user_id):
        role = self.role(guild)
        now = int(time.time())
        wanted = await self.db.one(
            """SELECT 1 FROM interests i JOIN role_events e ON i.event_id=e.id
             WHERE i.user_id=? AND e.status IN ('scheduled','active')
             AND (e.ends IS NULL OR e.ends>?) AND NOT EXISTS (
                SELECT 1 FROM reputation r WHERE r.user_id=i.user_id
                AND r.blocked_until>?
             ) LIMIT 1""",
            (user_id, now, now),
        )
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

    async def delta(self, event, user_id, added):
        self.changed()
        async with self.lock:
            if not self.initialized:
                self.requested = True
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
                        "INSERT OR IGNORE INTO interests "
                        "SELECT id,? FROM role_events WHERE id=? "
                        "AND status IN ('scheduled','active') AND (ends IS NULL OR ends>?)",
                        (user_id, event.id, int(time.time())),
                    )
                    new_subscription = bool(cur.rowcount)
                else:
                    await conn.execute(
                        "DELETE FROM interests WHERE event_id=? AND user_id=?", (event.id, user_id)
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

    async def event_changed(self, event, *, deleted=False):
        self.changed()
        async with self.lock:
            await self.store_event_change(event, deleted=deleted)

    async def store_event_change(self, event, *, deleted=False, candidates=None, ask=True):
        data = native_data(event)
        if deleted and data["status"] != "completed":
            data["status"] = "canceled"
        event_id = await self.bot.planner.sync_native(data)
        now = int(time.time())
        end = int(event.end_time.timestamp()) if event.end_time else None
        is_open = not deleted and eligible(data["status"], end, now)
        affected = await self.db.rows("SELECT user_id FROM interests WHERE event_id=?", (event.id,))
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
            raise UserError("Явка уже записана. Для правок открой /адм репутация список.")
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
        except discord.HTTPException as exc:
            raise event_request_error(exc) from exc
        blocked = await self.db.rows(
            "SELECT user_id FROM reputation WHERE blocked_until>?", (int(time.time()),)
        )
        return event, people.difference(row["user_id"] for row in blocked), native

    async def preview_attendance(self, event_id):
        async with self.lock:
            event, candidates, _ = await self.completion_plan(event_id)
            return event, candidates

    async def complete_with_attendance(
        self, event_id, actor, expected, absent, additional, *, excused=()
    ):
        async with self.lock:
            event, candidates, native = await self.completion_plan(event_id)
            if candidates != set(expected):
                raise UserError("Список записи изменился. Открой /адм событие завершить ещё раз.")
            absent = set(absent)
            if not absent <= candidates or not set(excused) <= candidates or set(excused) & absent:
                raise UserError("В списке отсутствующих есть участник вне списка записи.")
            if native:
                # Save the last complete Discord snapshot before changing its status.
                # If the API response is lost, the gateway/recovery path can still freeze this list.
                async with self.db.transaction() as conn:
                    roster = await conn.execute_fetchall(
                        "SELECT 1 FROM event_closures WHERE event_id=?", (event_id,)
                    )
                    if not roster:
                        await conn.execute("DELETE FROM interests WHERE event_id=?", (native.id,))
                        await conn.executemany(
                            "INSERT INTO interests(event_id,user_id) VALUES(?,?)",
                            [(native.id, user_id) for user_id in candidates],
                        )
                try:
                    completed = await native.edit(
                        status=discord.EventStatus.completed,
                        reason=f"Завершение Julian #{event_id} ({actor})",
                    )
                except discord.HTTPException as exc:
                    self.requested = True
                    raise event_request_error(exc) from exc
                await self.store_event_change(completed, candidates=candidates, ask=False)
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
            )
            self.requested = True
            return result

    async def reconcile(self):
        async with self.lock:
            guild = self.bot.get_guild(self.bot.config.guild_id)
            if not guild or guild.unavailable:
                return False
            try:
                role = self.role(guild)
                revision = self.revision
                events = await guild.fetch_scheduled_events()
                snapshots = []
                interests = []
                now = int(time.time())
                for event in events:
                    end = int(event.end_time.timestamp()) if event.end_time else None
                    snapshots.append((event.id, event.status.name, end))
                    if eligible(event.status.name, end, now):
                        # limit=None paginates past 100 subscribers.
                        async for user in event.users(limit=None):
                            if not user.bot:
                                interests.append((event.id, user.id))
                # Also find stale role holders after DB loss or events ending while offline.
                holders = set()
                async for member in guild.fetch_members(limit=None):
                    if any(r.id == role.id for r in member.roles) and not member.bot:
                        holders.add(member.id)
                if revision != self.revision:
                    self.requested = True
                    return False
                # Before replacing open subscriptions, preserve the last known list for roll call.
                event_ids = {}
                for event in events:
                    event_ids[event.id] = await self.bot.planner.sync_native(native_data(event))
                present = {e.id for e in events}
                known = await self.db.rows(
                    "SELECT e.id,e.discord_id,e.state FROM events e WHERE e.discord_id IS NOT NULL "
                    "AND (e.state NOT IN ('done','canceled') OR (e.state='done' AND EXISTS "
                    "(SELECT 1 FROM interests i WHERE i.event_id=e.discord_id)))"
                )
                missing = [item for item in known if item["discord_id"] not in present]
                async with self.db.transaction() as conn:
                    for native_id, status, end in snapshots:
                        event_id = event_ids[native_id]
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
                        await freeze_roster(conn, item["id"], item["discord_id"], now)
                        if item["state"] == "live":
                            await ask_attendance(conn, item["id"])
                # No open-role state is replaced until all authoritative REST reads succeed.
                async with self.db.transaction() as conn:
                    await conn.execute("DELETE FROM interests")
                    await conn.execute("DELETE FROM role_events")
                    await conn.executemany("INSERT INTO role_events VALUES(?,?,?)", snapshots)
                    await conn.executemany("INSERT OR IGNORE INTO interests VALUES(?,?)", interests)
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
                blocked = await self.db.rows(
                    "SELECT user_id FROM reputation WHERE blocked_until>?", (now,)
                )
                self.initialized = True
                self.requested = False
                failed = False
                desired = {user for _, user in interests} - {row["user_id"] for row in blocked}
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

    async def edit_calendar_event(self, event_id, actor, *, notify=False, **changes):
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
            await self.bot.planner.sync_native(native_data(native), actor=actor)
            if patch:
                self.requested = True
                if notify and event["side"] == "MEM":
                    async with self.db.transaction() as conn:
                        revision = (
                            await conn.execute_fetchall(
                                "SELECT max(revision) FROM changes "
                                "WHERE object_type='event' AND object_id=?",
                                (event_id,),
                            )
                        )[0][0]
                        summary = {
                            k: fields[k] for k in ("title", "description", "starts") if k in fields
                        }
                        await conn.execute(
                            "INSERT OR IGNORE INTO jobs(key,kind,subject_id,user_id,data) "
                            "SELECT 'event-edited:'||?||':'||?||':'||user_id,"
                            "'event_edited',?,user_id,? "
                            "FROM interests WHERE event_id=?",
                            (
                                event_id,
                                revision,
                                event_id,
                                json.dumps(summary, ensure_ascii=False),
                                native.id,
                            ),
                        )

    def publication_options(self, event, location, actor, channel_id):
        if event["side"] != "MEM":
            raise UserError("Публикация в Discord доступна для событий групп MEM.")
        if channel_id is not None and location is not None:
            raise UserError("Выбери голосовой канал или внешнее место.")
        if location is not None:
            location = clean(location, 100, "Место или ссылка")
        event_id = event["id"]
        replaced_id = event["discord_id"] if event["state"] == "canceled" else None
        if event["discord_id"] and replaced_id is None:
            raise UserError("Это событие уже связано с нативным событием Discord.")
        if replaced_id is None and event["state"] not in ("draft", "planning", "ready"):
            raise UserError("Для анонса переведи событие в подготовку или готово.")
        if event["starts"] is None:
            raise UserError("Для анонса укажи дату и время начала в команде или карточке события.")
        if event["starts"] <= time.time():
            raise UserError("Для анонса начало должно быть в будущем.")
        title = clean(event["title"], DISCORD_EVENT_TITLE_LIMIT, "Название события Discord")
        if channel_id is None and location is None:
            raise UserError("В /адм событие анонсировать выбери голосовой канал.")
        end = None if event["open_end"] else event["ends"]
        if location is not None and end is None:
            raise UserError("У внешнего события должно быть окончание. Укажи его в событии.")
        end_time = datetime.fromtimestamp(end, UTC) if end is not None else None
        guild = self.announcement_guild()
        if channel_id is not None:
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.VoiceChannel):
                raise UserError("Голосовой канал недоступен. Выбери другой канал для публикации.")
            venue = {"channel": channel, "entity_type": discord.EntityType.voice}
        else:
            venue = {"location": location, "entity_type": discord.EntityType.external}
        options = dict(
            name=title,
            start_time=datetime.fromtimestamp(event["starts"], UTC),
            end_time=end_time,
            privacy_level=discord.PrivacyLevel.guild_only,
            reason=f"Анонс события #{event_id}; организатор {actor}",
            **venue,
        )
        if event["description"]:
            options["description"] = event["description"]
        return guild, options, replaced_id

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
        # Hold the gateway importer until the event and its announcement are linked.
        async with self.lock:
            async with self.db.transaction() as conn:
                event = await require_event(conn, event_id)
            if expected and any(event[key] != value for key, value in expected.items()):
                raise UserError("Событие изменилось. Проверь его и вызови команду ещё раз.")
            schedule = event
            if scheduled_start is not None:
                schedule = event | {
                    "starts": scheduled_start,
                    "ends": scheduled_start + 1,
                    "open_end": 1,
                }
            guild, options, replaced_id = self.publication_options(
                schedule, location, actor, channel_id
            )
            if image is not None:
                options["image"] = image
            try:
                native = await guild.create_scheduled_event(**options)
            except ValueError as exc:
                if image is not None:
                    raise UserError("Для обложки нужен файл PNG, JPEG, GIF или WebP.") from exc
                raise
            except discord.HTTPException as exc:
                raise event_request_error(exc) from exc
            try:
                async with self.db.transaction() as conn:
                    current = await require_event(conn, event_id)
                    if current["discord_id"] != replaced_id or (
                        replaced_id is not None and current["state"] != "canceled"
                    ):
                        raise UserError("Событие уже было анонсировано.")
                    if replaced_id is not None:
                        await conn.execute(
                            "INSERT INTO superseded_events(discord_id) VALUES(?)", (replaced_id,)
                        )
                    state = "planning" if replaced_id is not None else current["state"]
                    await conn.execute(
                        "UPDATE events SET discord_id=?,state=?,starts=?,ends=?,open_end=? "
                        "WHERE id=?",
                        (
                            native.id,
                            state,
                            schedule["starts"],
                            schedule["ends"],
                            schedule["open_end"],
                            event_id,
                        ),
                    )
                    detail = {"id": native.id}
                    if replaced_id is not None:
                        detail["previous_discord_id"] = replaced_id
                    await audit(conn, event_id, actor, "event.announce", detail)
                    if post is not None:
                        await conn.execute(
                            "INSERT INTO event_announcements(native_id,event_id,channel_id,role_id)"
                            " VALUES(?,?,?,?)",
                            (native.id, event_id, *post),
                        )
                        await conn.execute(
                            "INSERT INTO announcement_defaults(id,channel_id,role_id) "
                            "VALUES(1,?,?) ON CONFLICT(id) DO NOTHING",
                            post,
                        )
            except Exception:
                # Compensate a failed local link so retrying cannot create an orphan duplicate.
                try:
                    await native.delete(reason="Не удалось сохранить привязку анонса")
                except discord.HTTPException:
                    log.exception("Unlinked native event %s must be removed manually", native.id)
                raise
            await self.bot.planner.sync_native(native_data(native))
            self.requested = True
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

    async def expire(self):
        """Honor explicit end times even if a Discord event is left in Active status."""
        if not self.initialized:
            return
        async with self.lock:
            now = int(time.time())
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
