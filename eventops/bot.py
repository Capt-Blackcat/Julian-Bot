import logging
import time

import discord
from discord import app_commands
from discord.ext import tasks

from .bot_feedback import dm_text, feedback_command
from .commands import install_commands
from .community import Community
from .community_ui import CommunityButton
from .db import Database
from .deliveries import process_delivery
from .domain import Planner, UserError
from .instance import acquire_instance
from .notifications import Notifier
from .publication import link_receipt, publication_trace
from .recovery import prune_audit
from .roles import RoleSync
from .settings import load_settings
from .task_dm import OpenTask
from .ui import PublicPanel

log = logging.getLogger(__name__)


class EventBot(discord.Client):
    def __init__(self, config):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.emojis_and_stickers = True
        intents.members = True
        intents.dm_messages = True
        intents.guild_scheduled_events = True
        super().__init__(
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            http_trace=publication_trace(),
        )
        self.instance_lock = None
        self.config = config
        self.db = Database(config.database_path, guild_id=config.guild_id)
        self.planner = Planner(self.db)
        self.roles = RoleSync(self)
        self.community = Community(self)
        self.notifier = Notifier(self)
        self.tree = app_commands.CommandTree(self)
        self.last_reconcile = 0
        self.last_prune = 0
        install_commands(self)

    async def setup_hook(self):
        self.instance_lock = acquire_instance(self.user.id, self.config.guild_id)
        await self.db.open()
        await self.db.write("UPDATE publication_requests SET uncertain=1 WHERE native_id IS NULL")
        for receipt in await self.db.rows(
            "SELECT * FROM publication_requests WHERE native_id IS NOT NULL"
        ):
            try:
                await link_receipt(self.db, receipt)
            except UserError as exc:
                log.warning("Publication receipt for event %s: %s", receipt["event_id"], exc)
        await load_settings(self)
        from .role_guard import refresh_protection

        await refresh_protection(self)
        self.add_view(PublicPanel(self))
        from .meetings import MeetingButton

        self.add_dynamic_items(CommunityButton, OpenTask, MeetingButton)
        await self.sync_commands()
        self.worker.start()
        self.notification_worker.start()
        self.community_worker.start()

    async def sync_commands(self):
        guild = discord.Object(id=self.config.guild_id)
        if self.tree.get_command("отзыв") is None:
            self.tree.copy_global_to(guild=guild)
            self.tree.clear_commands(guild=None)
            self.tree.add_command(feedback_command(self))
        await self.tree.sync(guild=guild)
        await self.tree.sync()

    async def close(self):
        import asyncio

        workers = (self.worker, self.notification_worker, self.community_worker)
        for worker in workers:
            worker.cancel()
        for worker in workers:
            if worker.get_task():
                try:
                    await worker.get_task()
                except asyncio.CancelledError:
                    pass
        await self.db.close()
        try:
            await super().close()
        finally:
            if self.instance_lock is not None:
                self.instance_lock.close()
                self.instance_lock = None

    async def on_ready(self):
        log.info("Ready as %s; configured guild=%s", self.user, self.config.guild_id)
        guild = self.get_guild(self.config.guild_id)
        if not guild:
            log.error("Configured guild is missing: check GUILD_ID and invite the bot")
        elif guild.chunked and not guild.unavailable:
            from .factions import member_departed

            for row in await self.db.rows("SELECT user_id FROM faction_members"):
                uid = row["user_id"]
                if guild.get_member(uid) is None:
                    try:
                        await guild.fetch_member(uid)
                    except discord.NotFound:
                        await member_departed(self.db, uid)
                    except discord.HTTPException:
                        log.warning("Could not verify faction membership for %s", uid)

        self.roles.requested = True

        async with self.db.transaction() as conn:
            from .factions import queue

            for row in await conn.execute_fetchall("SELECT id FROM factions"):
                await queue(conn, row["id"])

    async def on_message(self, message):
        if (
            message.guild is None
            and not message.author.bot
            and message.type in (discord.MessageType.default, discord.MessageType.reply)
        ):
            try:
                await message.channel.send(
                    dm_text("Я пока не читаю обращения в ЛС. С вопросами пишите в чат сервера."),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.Forbidden:
                pass

    async def on_resumed(self):
        self.roles.requested = True

    async def on_raw_member_remove(self, payload):
        if payload.guild_id == self.config.guild_id:
            from .factions import member_departed

            await member_departed(self.db, payload.user.id)

    async def on_member_join(self, member):
        if member.guild.id == self.config.guild_id:
            self.roles.requested = True

            from .factions import queue

            async with self.db.transaction() as conn:
                rows = await conn.execute_fetchall(
                    "SELECT faction_id FROM faction_members WHERE user_id=?", (member.id,)
                )
                for row in rows:
                    await queue(conn, row["faction_id"], member.id)

    async def on_guild_role_delete(self, role):
        if role.guild.id == self.config.guild_id:
            from .factions import queue

            async with self.db.transaction() as conn:
                rows = await conn.execute_fetchall(
                    "SELECT id FROM factions WHERE role_id=?", (role.id,)
                )
                for row in rows:
                    await queue(conn, row["id"])

    async def on_scheduled_event_user_add(self, event, user):
        if event.guild_id == self.config.guild_id:
            await self.roles.delta(event, user.id, True)

    async def on_scheduled_event_user_remove(self, event, user):
        if event.guild_id == self.config.guild_id:
            await self.roles.delta(event, user.id, False)

    async def on_scheduled_event_create(self, event):
        if event.guild_id == self.config.guild_id:
            await self.roles.event_changed(event)

    async def on_scheduled_event_update(self, before, after):
        if after.guild_id == self.config.guild_id:
            await self.roles.event_changed(after)

    async def on_scheduled_event_delete(self, event):
        if event.guild_id == self.config.guild_id:
            await self.roles.event_changed(event, deleted=True)

    @tasks.loop(seconds=30)
    async def worker(self):
        try:
            from .purge import process_native_purges

            now = time.monotonic()
            await process_native_purges(self)
            await self.roles.start_due()
            if self.roles.requested or now - self.last_reconcile >= self.config.reconcile_seconds:
                await self.roles.reconcile()
                self.last_reconcile = time.monotonic()
            await self.roles.expire()
        except Exception:
            log.exception("Background cycle failed; next cycle will retry")

    @worker.before_loop
    async def before_worker(self):
        await self.wait_until_ready()

    @tasks.loop(seconds=30)
    async def notification_worker(self):
        try:
            await self.notifier.process(native_ready=self.roles.initialized)
        except Exception:
            log.exception("Notification cycle failed")

    @notification_worker.before_loop
    async def before_notifications(self):
        await self.wait_until_ready()

    @tasks.loop(seconds=20)
    async def community_worker(self):
        try:
            await self.community.process()
            await process_delivery(self)
            from .journal import flush

            await flush(self)
            from .factions import sync_roles

            await sync_roles(self)
            now = time.monotonic()
            if now - self.last_prune >= 3600:
                await prune_audit(self.db)
                self.last_prune = now
        except Exception:
            log.exception("Community delivery cycle failed")

    @community_worker.before_loop
    async def before_community(self):
        await self.wait_until_ready()
