"""Native Discord subscriptions are authoritative; SQLite survives interrupted API calls."""

import asyncio
import logging
import time
from datetime import UTC, datetime

import discord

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
        organizer_role = guild.get_role(self.bot.config.organizer_role_id)
        if not organizer_role or organizer_role.is_default():
            raise RuntimeError("Роль ORGANIZER_ROLE_ID не найдена")
        if role.permissions.administrator or role.permissions.manage_roles:
            raise RuntimeError("Ивентовый не должна выдавать Администратор или Управлять ролями")
        return role

    async def apply_user(self, guild, user_id):
        role = self.role(guild)
        wanted = await self.db.one(
            """SELECT 1 FROM interests i JOIN role_events e ON i.event_id=e.id
             WHERE i.user_id=? AND e.status IN ('scheduled','active')
             AND (e.ends IS NULL OR e.ends>?) LIMIT 1""",
            (user_id, int(time.time())),
        )
        try:
            # A fresh member avoids stale role caches on rapid add/remove interactions.
            member = await guild.fetch_member(user_id)
            if member.bot:
                return
            has_role = any(r.id == role.id for r in member.roles)
            if wanted and not has_role:
                await member.add_roles(role, reason="Интересно: есть открытые подписки")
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
            async with self.db.transaction() as conn:
                await conn.execute(
                    "INSERT OR REPLACE INTO role_events VALUES(?,?,?)",
                    (event.id, event.status.name, end),
                )
                if added and eligible(event.status.name, end):
                    await conn.execute(
                        "INSERT OR IGNORE INTO interests VALUES(?,?)", (event.id, user_id)
                    )
                else:
                    await conn.execute(
                        "DELETE FROM interests WHERE event_id=? AND user_id=?", (event.id, user_id)
                    )
            try:
                await self.apply_user(guild, user_id)
            except (discord.HTTPException, RuntimeError) as exc:
                self.failed(exc)

    def failed(self, exc):
        self.last_error = str(exc)
        self.requested = True
        log.error("Role synchronization failed: %s", exc)

    async def event_changed(self, event, *, deleted=False):
        self.changed()
        async with self.lock:
            data = native_data(event)
            if deleted:
                data["status"] = "canceled"
            await self.bot.planner.sync_native(data)
            end = int(event.end_time.timestamp()) if event.end_time else None
            affected = await self.db.rows(
                "SELECT user_id FROM interests WHERE event_id=?", (event.id,)
            )
            async with self.db.transaction() as conn:
                await conn.execute(
                    "INSERT OR REPLACE INTO role_events VALUES(?,?,?)",
                    (event.id, data["status"], end),
                )
                if deleted or not eligible(data["status"], end):
                    await conn.execute("DELETE FROM interests WHERE event_id=?", (event.id,))
            if self.initialized:
                guild = self.bot.get_guild(self.bot.config.guild_id)
                if guild:
                    for item in affected:
                        try:
                            await self.apply_user(guild, item["user_id"])
                        except (discord.HTTPException, RuntimeError) as exc:
                            self.failed(exc)
            self.requested = True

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
                # No state is replaced until ALL authoritative REST reads succeed.
                async with self.db.transaction() as conn:
                    await conn.execute("DELETE FROM interests")
                    await conn.execute("DELETE FROM role_events")
                    await conn.executemany("INSERT INTO role_events VALUES(?,?,?)", snapshots)
                    await conn.executemany("INSERT OR IGNORE INTO interests VALUES(?,?)", interests)
                for event in events:
                    await self.bot.planner.sync_native(native_data(event))
                # Missing native events ended or were deleted while offline.
                known = await self.db.rows(
                    "SELECT id,discord_id,state FROM events WHERE discord_id IS NOT NULL "
                    "AND state NOT IN ('done','canceled')"
                )
                present = {e.id for e in events}
                for item in known:
                    if item["discord_id"] not in present:
                        async with self.db.transaction() as conn:
                            await conn.execute(
                                "UPDATE events SET state='done' WHERE id=?", (item["id"],)
                            )
                            from .domain import audit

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
                desired = {user for _, user in interests}
                for user_id in holders ^ desired:
                    try:
                        await self.apply_user(guild, user_id)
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

    async def edit_calendar_event(self, event_id, actor, **changes):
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

    def publication_options(self, event, location, actor, channel_id):
        if channel_id is not None and location is not None:
            raise UserError("Выбери голосовой канал или внешнее место.")
        if location is not None:
            location = clean(location, 100, "Место или ссылка")
        event_id = event["id"]
        replaced_id = event["discord_id"] if event["state"] == "canceled" else None
        if event["discord_id"] and replaced_id is None:
            raise UserError("Это событие уже связано с нативным событием Discord.")
        if replaced_id is None and event["state"] not in ("planning", "ready"):
            raise UserError("Для анонса переведи событие в подготовку или готово.")
        if event["starts"] is None:
            raise UserError("Для анонса укажи дату и время начала в карточке события.")
        if event["starts"] <= time.time():
            raise UserError("Для анонса начало должно быть в будущем.")
        title = clean(event["title"], DISCORD_EVENT_TITLE_LIMIT, "Название события Discord")
        if channel_id is None and location is None:
            raise UserError("В /событие анонсировать выбери голосовой канал или укажи место.")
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
        self, event_id, location, actor, *, channel_id=None, image=None, post=None, expected=None
    ):
        # Hold the gateway importer until the event and its announcement are linked.
        async with self.lock:
            async with self.db.transaction() as conn:
                event = await require_event(conn, event_id)
            if expected and any(event[key] != value for key, value in expected.items()):
                raise UserError("Событие изменилось. Проверь его и вызови команду ещё раз.")
            guild, options, replaced_id = self.publication_options(
                event, location, actor, channel_id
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
                        "UPDATE events SET discord_id=?,state=? WHERE id=?",
                        (native.id, state, event_id),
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

    async def expire(self):
        """Honor explicit end times even if a Discord event is left in Active status."""
        if not self.initialized:
            return
        async with self.lock:
            rows = await self.db.rows(
                "SELECT DISTINCT i.user_id FROM interests i JOIN role_events e ON e.id=i.event_id "
                "WHERE e.ends IS NOT NULL AND e.ends<=?",
                (int(time.time()),),
            )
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
