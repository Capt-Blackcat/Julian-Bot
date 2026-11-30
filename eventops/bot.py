import logging
import time

import discord
from discord import app_commands
from discord.ext import tasks

from .commands import install_commands
from .db import Database
from .domain import Planner, date_range
from .roles import RoleSync
from .ui import PublicPanel, calendar_embed

log = logging.getLogger(__name__)


class EventBot(discord.Client):
    def __init__(self, config):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True
        intents.guild_scheduled_events = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.config = config
        self.db = Database(config.database_path)
        self.planner = Planner(self.db)
        self.roles = RoleSync(self)
        self.tree = app_commands.CommandTree(self)
        self.dirty = True
        self.last_reconcile = 0
        self.last_panel_refresh = 0
        self.panel_hashes = {}
        install_commands(self)

    async def setup_hook(self):
        await self.db.open()
        self.add_view(PublicPanel(self))
        guild = discord.Object(id=self.config.guild_id)
        self.tree.copy_global_to(guild=guild)
        # Register only in the configured guild: instant updates, no global command exposure.
        await self.tree.sync(guild=guild)
        self.worker.start()

    async def close(self):
        self.worker.cancel()
        if self.worker.get_task():
            import asyncio

            try:
                await self.worker.get_task()
            except asyncio.CancelledError:
                pass
        await self.db.close()
        await super().close()

    async def on_ready(self):
        log.info("Ready as %s; configured guild=%s", self.user, self.config.guild_id)
        if not self.get_guild(self.config.guild_id):
            log.error("Configured guild is missing: check GUILD_ID and invite the bot")
        self.roles.requested = True

    async def on_resumed(self):
        self.roles.requested = True

    async def on_member_join(self, member):
        if member.guild.id == self.config.guild_id:
            self.roles.requested = True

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

    async def refresh_panels(self):
        for panel in await self.db.rows("SELECT * FROM panels"):
            try:
                a, b = panel["starts"], panel["ends"]
                if a is None:
                    a, b = date_range(None, None, self.config.timezone)
                rows = await self.planner.list_events(a, b, private=False)
                embed, _, _ = calendar_embed(
                    rows, self.config.timezone, private=False, starts=a, ends=b
                )
                digest = str(embed.to_dict())
                if self.panel_hashes.get(panel["message_id"]) == digest:
                    continue
                channel = self.get_channel(panel["channel_id"]) or await self.fetch_channel(
                    panel["channel_id"]
                )
                await channel.get_partial_message(panel["message_id"]).edit(
                    embed=embed, view=PublicPanel(self)
                )
                self.panel_hashes[panel["message_id"]] = digest
            except discord.NotFound:
                await self.db.write("DELETE FROM panels WHERE message_id=?", (panel["message_id"],))
                self.panel_hashes.pop(panel["message_id"], None)
            except discord.HTTPException:
                log.exception("Cannot update panel %s", panel["message_id"])
        self.dirty = False

    @tasks.loop(seconds=30)
    async def worker(self):
        try:
            now = time.monotonic()
            if self.roles.requested or now - self.last_reconcile >= self.config.reconcile_seconds:
                await self.roles.reconcile()
                self.last_reconcile = time.monotonic()
            await self.roles.expire()
            if self.dirty or now - self.last_panel_refresh >= 60:
                await self.refresh_panels()
                self.last_panel_refresh = time.monotonic()
        except Exception:
            log.exception("Background cycle failed; next cycle will retry")

    @worker.before_loop
    async def before_worker(self):
        await self.wait_until_ready()
