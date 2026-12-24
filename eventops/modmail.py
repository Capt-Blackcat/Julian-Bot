"""Discord-only support relay. SQLite stores routing and receipt IDs, never message bodies."""

import asyncio
import json
import logging
from contextlib import ExitStack

import discord

from .access import verified_member

log = logging.getLogger(__name__)
MENTIONS = discord.AllowedMentions.none()
UNAVAILABLE = "Поддержка через ЛС пока недоступна. Обратись к команде в чате сервера."


def support_forum(guild, channel_id):
    forum = guild.get_channel(channel_id)
    if not isinstance(forum, discord.ForumChannel):
        return None
    if forum.permissions_for(guild.default_role).view_channel or forum.flags.require_tag:
        return None
    permissions = forum.permissions_for(guild.me)
    if not all(
        (
            permissions.view_channel,
            permissions.send_messages,
            permissions.send_messages_in_threads,
            permissions.attach_files,
            permissions.read_message_history,
            permissions.manage_threads,
        )
    ):
        return None
    return forum


async def relay(message, destination, prefix):
    text = "\n".join(filter(None, (prefix, message.content)))
    chunks = [text[start : start + 2000] for start in range(0, len(text), 2000)]
    for chunk in chunks:
        await destination.send(chunk, allowed_mentions=MENTIONS, suppress_embeds=False)

    # Send independently so one rejected upload cannot discard other attachments.
    for attachment in message.attachments:
        try:
            with ExitStack() as stack:
                file = await attachment.to_file(use_cached=True, spoiler=attachment.is_spoiler())
                stack.callback(file.close)
                await destination.send(file=file, allowed_mentions=MENTIONS)
        except (discord.HTTPException, OSError):
            log.warning("Support attachment upload failed: attachment=%s", attachment.id)
            await destination.send(
                f"Вложение не удалось загрузить повторно: {attachment.url}",
                allowed_mentions=MENTIONS,
                suppress_embeds=False,
            )

    # Sticker IDs are not necessarily usable in another guild or a DM.
    for sticker in message.stickers:
        await destination.send(
            str(sticker.url), allowed_mentions=MENTIONS, suppress_embeds=False
        )


class Modmail:
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.locks = [asyncio.Lock() for _ in range(32)]

    async def on_message(self, message):
        if (
            message.author.bot
            or message.webhook_id
            or message.type not in (discord.MessageType.default, discord.MessageType.reply)
        ):
            return
        if not (message.content or message.attachments or message.stickers):
            return
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if message.guild is None:
            async with self.locks[message.author.id % len(self.locks)]:
                await self.receive(guild, message)
        elif (
            guild
            and message.guild.id == guild.id
            and isinstance(message.channel, discord.Thread)
            and not message.content.lstrip().startswith("//")
        ):
            await self.reply(guild, message)

    async def options(self, guild):
        cfg = await self.db.one("SELECT support_forum_id,support_roles FROM instance WHERE id=1")
        roles = set(json.loads(cfg["support_roles"]))
        if not guild or not self.bot.config.modmail_enabled or not roles:
            return None, roles
        return support_forum(guild, cfg["support_forum_id"]), roles

    async def claim(self, message_id):
        async with self.db.transaction() as conn:
            result = await conn.execute(
                "INSERT OR IGNORE INTO support_receipts(message_id) VALUES(?)", (message_id,)
            )
            return result.rowcount == 1

    async def tell(self, channel, content):
        try:
            await channel.send(content, allowed_mentions=MENTIONS)
            return True
        except discord.HTTPException:
            return False

    async def receive(self, guild, message):
        if not await self.claim(message.id):
            return
        try:
            forum, _ = await self.options(guild)
            member = await verified_member(guild, message.author.id) if forum else None
            if not member:
                await self.tell(message.channel, UNAVAILABLE)
                return
            uid = member.id
            old = await self.db.one("SELECT * FROM support_threads WHERE user_id=?", (uid,))
            thread = await self.thread_for(guild, forum, member, old)
            current, _ = await self.options(guild)
            if not current or current.id != thread.parent_id:
                await self.tell(message.channel, UNAVAILABLE)
                return
            if thread.archived:
                thread = await thread.edit(archived=False)
            await relay(message, thread, "**Участник**")
        except discord.HTTPException as exc:
            log.warning("Support intake failed: message=%s status=%s", message.id, exc.status)
            await self.tell(
                message.channel, "Не удалось подтвердить доставку в поддержку. Попробуй позже."
            )

    async def thread_for(self, guild, forum, member, old):
        uid = member.id
        if old and old["forum_id"] == forum.id and old["thread_id"]:
            try:
                thread = await self.bot.fetch_channel(old["thread_id"])
            except discord.NotFound:
                thread = None
            if isinstance(thread, discord.Thread) and thread.parent_id == forum.id:
                return thread
        suffix = f" · {uid}"
        thread = None
        if old and old["forum_id"] == forum.id and not old["thread_id"]:
            # An earlier create may have reached Discord before its response or the DB write.
            def matches(t):
                return (
                    t.parent_id == forum.id
                    and t.owner_id == self.bot.user.id
                    and t.name.endswith(suffix)
                )

            thread = next((t for t in await guild.active_threads() if matches(t)), None)
            if thread is None:
                async for archived in forum.archived_threads(limit=None):
                    if matches(archived):
                        thread = archived
                        break
        await self.db.write(
            "INSERT INTO support_threads(user_id,forum_id,notified) VALUES(?,?,1) "
            "ON CONFLICT(user_id) DO UPDATE SET forum_id=excluded.forum_id, "
            "thread_id=NULL,notified=1",
            (uid, forum.id),
        )
        if thread is None:
            name = " ".join(member.display_name.split()) or "Участник"
            created = await forum.create_thread(
                name=name[: 100 - len(suffix)] + suffix,
                content=(
                    "Ответы команды в этом обсуждении Julian отправляет участнику в ЛС. "
                    "Начни сообщение с `//`, чтобы оставить внутреннюю заметку."
                ),
                allowed_mentions=MENTIONS,
            )
            thread = created.thread
        await self.db.write(
            "UPDATE support_threads SET thread_id=? WHERE user_id=?", (thread.id, uid)
        )
        return thread

    async def reply(self, guild, message):
        forum, roles = await self.options(guild)
        if not forum or message.channel.parent_id != forum.id:
            return
        ticket = await self.db.one(
            "SELECT user_id FROM support_threads WHERE forum_id=? AND thread_id=?",
            (forum.id, message.channel.id),
        )
        if not ticket:
            return
        try:
            sender = await verified_member(guild, message.author.id)
            if not sender or roles.isdisjoint(role.id for role in sender.roles):
                return
            if not await self.claim(message.id):
                return
            recipient = await verified_member(guild, ticket["user_id"])
            if not recipient:
                await self.tell(message.channel, "Ответ не доставлен. Участник покинул сервер.")
                return
            current, roles = await self.options(guild)
            if (
                not current
                or current.id != forum.id
                or roles.isdisjoint(role.id for role in sender.roles)
            ):
                return
            # A new ticket after deletion or a forum change invalidates the old route.
            if not await self.db.one(
                "SELECT 1 FROM support_threads WHERE user_id=? AND forum_id=? AND thread_id=?",
                (recipient.id, forum.id, message.channel.id),
            ):
                return
            await relay(message, recipient, "")
        except discord.Forbidden:
            await self.tell(
                message.channel, "Ответ не доставлен. Проверь доступность ЛС участника."
            )
        except discord.HTTPException as exc:
            log.warning("Support reply failed: message=%s status=%s", message.id, exc.status)
            await self.tell(message.channel, "Discord не подтвердил доставку ответа.")
