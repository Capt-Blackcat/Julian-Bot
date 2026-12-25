"""Подтверждённая доставка постов, рассылок и уведомлений задач."""

import asyncio
import csv
import io
import json
import logging
import time
from uuid import uuid4

import discord
from discord import app_commands

from .access import organizer, require_home, staff, staff_channel, verified_member
from .bot_feedback import dm_text, interaction_text
from .domain import (
    ENTRY_NAMES,
    TASK_STATE_LABELS,
    UserError,
    active_task,
    assigned_member,
    audience_ids,
    entry_kind,
    group_key,
    record_change,
    task_code,
    task_stage,
)
from .notice_cards import task_notice
from .notifications import destination, publication_destination
from .ui import (
    SafeView,
    consume_confirmation,
    error_reply,
    escaped,
    event_number,
    matching_events,
    require_organizer,
    selected_channel,
    selection,
    stamp,
)

log = logging.getLogger(__name__)


async def enqueue_delivery(db, operation, actor, targets):
    if not targets or len(targets) > 50:
        raise UserError("За раз доступно от 1 до 50 получателей.")
    async with db.transaction() as conn:
        await store_delivery(conn, operation, actor, targets)


async def store_delivery(conn, operation, actor, targets, *, scheduled=False):
    prior = await conn.execute_fetchall(
        "SELECT actor_id FROM deliveries WHERE operation=? LIMIT 1", (operation,)
    )
    if prior:
        if prior[0][0] != actor:
            raise UserError("Открой свой предпросмотр.")
        return
    used = (
        await conn.execute_fetchall(
            "SELECT count(*) FROM deliveries WHERE actor_id=? AND created>unixepoch()-86400 "
            "AND operation NOT LIKE 'auto-adm:%'",
            (actor,),
        )
    )[0][0]
    if not scheduled and used + len(targets) > 100:
        raise UserError("Доступно до 100 доставок в сутки на организатора.")
    pending = (
        await conn.execute_fetchall(
            "SELECT count(*) FROM deliveries WHERE status IN ('queued','sending')"
        )
    )[0][0]
    if pending + len(targets) > 1000:
        raise UserError("Очередь заполнена. Повтори позже.")
    await conn.executemany(
        "INSERT INTO deliveries(operation,actor_id,kind,target,data) VALUES(?,?,?,?,?)",
        [
            (operation, actor, k, target, json.dumps(data, ensure_ascii=False))
            for k, target, data in targets
        ],
    )
    object_id = (
        await conn.execute_fetchall(
            "SELECT min(id) FROM deliveries WHERE operation=?", (operation,)
        )
    )[0][0]
    await record_change(
        conn,
        actor,
        "publish",
        "delivery.enqueue",
        "delivery",
        object_id,
        {"recipients": len(targets), "operation": operation},
    )


async def delivery_body(bot, guild, row):
    data = json.loads(row["data"])
    member = await verified_member(guild, row["target"]) if row["kind"] == "dm" else None
    if row["kind"] == "dm" and not member:
        return None
    if (
        member
        and data.get("audience_role")
        and data["audience_role"] not in {role.id for role in member.roles}
    ):
        return None
    is_staff = member and staff(guild, member, bot.config.organizer_role_id)
    actor = (
        member
        if member and member.id == row["actor_id"]
        else await verified_member(guild, row["actor_id"])
    )
    if not actor or not staff(guild, actor, bot.config.organizer_role_id):
        return None
    channel = role = None
    source = data["source"]
    if row["kind"] == "channel":
        if source == "post":
            channel, role = await publication_destination(
                bot, guild, row["target"], data.get("role"), actor=actor
            )
        else:
            channel, role = destination(guild, row["target"], data.get("role"), actor=actor)
    view = None
    summary = None
    details = None
    if source == "project":
        return await project_delivery(bot, data, member)
    if source == "meeting":
        from .meetings import delivery

        return await delivery(bot, guild, data, member, channel)
    if source == "adm_notice":
        from .adm_notices import delivery

        return await delivery(bot, guild, data, member, channel, role, is_staff)
    if source == "post":
        body = data["text"]
    elif source == "task":
        task = await bot.planner.task(data["id"])
        if not task or not active_task(task) or (member and not assigned_member(task, member)):
            return None
        if (
            channel
            and task["side"] == "ADM"
            and not staff_channel(guild, channel, bot.config.organizer_role_id)
        ):
            return None
        if member:
            from .task_dm import task_link

            view = await task_link(bot, task["id"], member.id)
        details = task_notice(task, show_context=bool(channel or is_staff or task["side"] == "MEM"))
        body = "🔔 Уведомление о задаче"
    elif source in ("group", "event"):
        if source == "event":
            event = await bot.planner.event(data["id"])
            events = [event] if event else []
        else:
            events = await bot.planner.all_events(group_id=data["id"], limit=251)
        visible = []
        for event in events[:250]:
            if event["state"] in ("done", "canceled"):
                continue
            if is_staff:
                visible.append(event)
            elif (
                event["side"] == "MEM"
                and event["discord_id"]
                and event["state"] not in ("draft", "canceled")
            ):
                try:
                    native = guild.get_scheduled_event(event["discord_id"])
                    if not native:
                        native = await guild.fetch_scheduled_event(
                            event["discord_id"], with_counts=False
                        )
                except discord.NotFound:
                    continue
                if native.status in (discord.EventStatus.canceled, discord.EventStatus.completed):
                    continue
                channel = guild.get_channel(native.channel_id) if native.channel_id else None
                if native.channel_id and not (
                    channel and channel.permissions_for(member).view_channel
                ):
                    continue
                visible.append(event)
        if not visible:
            return None
        body = "События\n" + "\n".join(f"• {escaped(e['title'])}" for e in visible[:8])
        summary = visible
    else:
        user_id = data["id"]
        if not is_staff and row["target"] != user_id:
            return None
        from .domain import member_roles

        rows = await bot.planner.assigned_tasks(
            user_id, roles=await member_roles(bot, user_id), limit=251
        )
        rows = [r for r in rows if active_task(r)]
        if not rows:
            return None
        body = "Назначенные задачи\n" + "\n".join(
            f"• #{item['id']} · {escaped(item['title'])}" for item in rows[:8]
        )
        summary = rows
    allowed = discord.AllowedMentions.none()
    if role:
        allowed = discord.AllowedMentions(
            everyone=False, roles=[role], users=False, replied_user=False
        )
        body = f"{role.mention}\n{body}"
    opts = {"allowed_mentions": allowed}
    if details:
        opts["embed"] = details
    if view:
        opts["view"] = view
    if summary and len(summary) > 8:
        doc = io.StringIO()
        writer = csv.writer(doc)
        writer.writerow(["ID", "Название", "Срок (UTC Unix)"])
        for item in summary[:250]:
            title = item["title"]
            if title.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
                title = "'" + title
            writer.writerow([item["id"], title, item["deadline"]])
        opts["file"] = discord.File(
            io.BytesIO(doc.getvalue().encode("utf-8-sig")), filename="julian.csv"
        )
        body += "\nДо 250 записей в приложенной сводке."
    if data.get("attachment"):
        from base64 import b64decode

        opts["file"] = discord.File(
            io.BytesIO(b64decode(data["attachment"])), filename=data["filename"]
        )
    if data.get("embed"):
        opts["embed"] = discord.Embed(description=data["text"][:1800])
        body = role.mention if role else None
    content = body[:1950] if body else None
    return member or channel, dm_text(content) if member else content, opts


async def process_delivery(bot):
    guild = bot.get_guild(bot.config.guild_id)
    if not guild or guild.unavailable:
        return
    now = int(time.time())
    rows = await bot.db.rows(
        "SELECT * FROM deliveries WHERE status='queued' AND retry_at<=? ORDER BY id LIMIT 15",
        (now,),
    )
    for row in rows:
        async with bot.db.transaction() as conn:
            claim = await conn.execute(
                "UPDATE deliveries SET status='sending',attempts=attempts+1 "
                "WHERE id=? AND status='queued' AND retry_at<=?",
                (row["id"], now),
            )
            if not claim.rowcount:
                continue
        status, retry = "skipped", 0
        attempted = False
        try:
            target = await delivery_body(bot, guild, row)
            if target:
                destination_obj, body, options = target
                attempted = True
                await destination_obj.send(body, **options)
                status = "sent"
        except (discord.Forbidden, discord.NotFound, UserError):
            status = "denied"
        except discord.HTTPException as exc:
            if (exc.status == 429 or not attempted and exc.status >= 500) and row["attempts"] < 3:
                status, retry = "queued", now + 60 * (2 ** row["attempts"])
            else:
                status = "uncertain" if attempted and exc.status >= 500 else "failed"
        except (TimeoutError, OSError):
            status = "uncertain" if attempted else "failed"
        except Exception:
            log.exception("Delivery %s failed", row["id"])
            status = "uncertain" if attempted else "failed"
        from .failures import FAILURES, annotate, preview

        async with bot.db.transaction() as conn:
            await conn.execute(
                "UPDATE deliveries SET status=?,retry_at=? WHERE id=?", (status, retry, row["id"])
            )
            if attempted and status in FAILURES:
                await annotate(conn, "deliveries", [row["id"]], preview(body, options))


class DeliveryConfirmation(SafeView):
    def __init__(self, bot, user_id, targets, *, task_card=None):
        super().__init__(bot, user_id)
        self.task_card = task_card
        self.operation = uuid4().hex
        self.targets = targets

    async def interaction_check(self, interaction):
        if not self.task_card:
            return await super().interaction_check(interaction)
        try:
            await self.task_card.admin_check(interaction)
        except UserError as exc:
            await error_reply(interaction, exc)
            return False
        return True

    @discord.ui.button(label="Подтвердить отправку", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        if self.task_card:
            await self.task_card.admin_check(interaction)
        else:
            require_organizer(self.bot, interaction, user_id=self.user_id)
        if not await consume_confirmation(self, interaction):
            return
        for kind, target, data in self.targets:
            if kind == "channel" and data.get("source") == "post":
                await publication_destination(
                    self.bot, interaction.guild, target, data.get("role"), actor=interaction.user
                )
        await enqueue_delivery(self.bot.db, self.operation, self.user_id, self.targets)
        await interaction.edit_original_response(
            content=interaction_text(
                interaction,
                f"В очереди {len(self.targets)}. Код для проверки доставки: {self.operation}.",
            ),
            view=None,
            embed=None,
        )


async def editable_post(bot, channel, message_id):
    try:
        message = await channel.fetch_message(message_id)
    except (discord.NotFound, discord.Forbidden) as exc:
        raise UserError("Пост недоступен. Проверь канал и ID сообщения.") from exc
    validate_post(bot, message)
    return message


def validate_post(bot, message):
    if (
        message.author.id != bot.user.id
        or message.webhook_id
        or message.components
        or message.type not in (discord.MessageType.default, discord.MessageType.reply)
    ):
        raise UserError("Можно править текстовые посты Julian без интерактивных кнопок.")


async def preview_post_edit(bot, interaction, lock, message, text, *, formatted=False):
    formatted = formatted or any(embed.type == "rich" for embed in message.embeds)
    await interaction.followup.send(
        f"Сохранить новый текст для этого поста? {message.jump_url}",
        embed=discord.Embed(description=text),
        view=PostEditConfirmation(bot, interaction.user.id, lock, message, text, formatted),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


class PostEditForm(discord.ui.Modal, title="Редактировать пост"):
    def __init__(self, bot, actor, lock, message):
        super().__init__(timeout=600)
        self.bot, self.actor, self.lock, self.message = bot, actor, lock, message
        formatted = next((e.description for e in message.embeds if e.type == "rich"), None)
        self.text = discord.ui.TextInput(
            label="Текст поста",
            default=(formatted or message.content)[:1800],
            max_length=1800,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(self.text)

    async def on_submit(self, interaction):
        require_organizer(self.bot, interaction, user_id=self.actor)
        if not str(self.text).strip():
            raise UserError("Введи текст поста.")
        await publication_destination(
            self.bot, interaction.guild, self.message.channel.id, actor=interaction.user
        )
        await interaction.response.defer(ephemeral=True, thinking=True)
        await preview_post_edit(self.bot, interaction, self.lock, self.message, str(self.text))

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class PostEditConfirmation(SafeView):
    def __init__(self, bot, actor, lock, message, text, formatted):
        super().__init__(bot, actor)
        self.lock, self.message = lock, message
        self.text, self.formatted = text, formatted

    @discord.ui.button(label="Сохранить правки", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        if not await consume_confirmation(self, interaction):
            return
        async with self.lock:
            require_organizer(self.bot, interaction, user_id=self.user_id)
            channel, _ = await publication_destination(
                self.bot, interaction.guild, self.message.channel.id, actor=interaction.user
            )
            message = await editable_post(self.bot, channel, self.message.id)
            if (message.edited_at, message.content) != (
                self.message.edited_at,
                self.message.content,
            ):
                raise UserError("Пост уже изменился. Открой предпросмотр заново.")
            await message.edit(
                content=None if self.formatted else self.text,
                embed=discord.Embed(description=self.text) if self.formatted else None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            async with self.bot.db.transaction() as conn:
                await record_change(
                    conn,
                    self.user_id,
                    "edit",
                    "post.edit",
                    "post",
                    message.id,
                    {"channel": channel.id},
                )
        await interaction.edit_original_response(
            content=f"Пост обновлён. {message.jump_url}", embed=None, view=None
        )


async def preview(interaction, bot, targets, body, *, task_card=None):
    if not targets or len(targets) > 50:
        raise UserError("Выбери от 1 до 50 допустимых получателей.")
    await interaction.followup.send(
        content=interaction_text(interaction, body[:1950]),
        view=DeliveryConfirmation(bot, interaction.user.id, targets, task_card=task_card),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def open_project_tasks(bot, project_id):
    return [task for task in await bot.planner.tasks(project_id) if task["state"] != "done"]


async def project_delivery(bot, data, member):
    project = await bot.planner.event(data["id"])
    if (
        not member
        or not project
        or project["state"] in ("done", "canceled")
        or entry_kind(project) != "project"
    ):
        return None
    tasks = await open_project_tasks(bot, project["id"])
    if not tasks or (
        data["assignees_only"] and not any(assigned_member(task, member) for task in tasks)
    ):
        return None
    body, options = project_report(bot, project, tasks, dm=True)
    return member, body, options


def project_report(bot, project, tasks, *, dm, prefix=""):
    title = f"Проект #{project['id']} · {project['title']}"
    header = f"{title}\nОткрытых задач · {len(tasks)}"
    lines = [header]
    if project["description"]:
        lines.append(project["description"])
    tz = bot.config.timezone
    for task in tasks:
        stage = TASK_STATE_LABELS[task_stage(task)]
        deadline = stamp(task["deadline"], tz) if task["deadline"] is not None else "не задан"
        line = f"{task_code(task)} · {task['title']}\n{stage} · Срок: {deadline}"
        if task["description"]:
            line += "\n" + task["description"]
        lines.append(line)
    report = "\n\n".join(lines)
    options = {"allowed_mentions": discord.AllowedMentions.none()}

    def message(text):
        text = f"{prefix}\n{text}" if prefix else text
        return dm_text(text) if dm else text

    body = message(escaped(report))
    # Count UTF-16 code units to leave room for astral emoji in Discord.
    if len(body.encode("utf-16-le")) > 2 * 2000:
        body = message(f"{escaped(header)}\nВсе открытые задачи в приложенном файле.")
        options["file"] = discord.File(
            io.BytesIO(report.encode("utf-8-sig")), filename=f"julian-project-{project['id']}.txt"
        )
    return body, options


class ProjectNotice(discord.ui.Modal, title="Отправить открытые задачи проекта"):
    def __init__(self, card):
        super().__init__(timeout=600)
        self.card = card
        self.recipient = discord.ui.MentionableSelect(
            placeholder="Найди роль или участника", min_values=0, required=False
        )
        self.add_item(
            discord.ui.Label(
                text="Кому отправить в ЛС",
                description="Оставь пустым для всех ответственных за открытые задачи.",
                component=self.recipient,
            )
        )

    async def on_submit(self, interaction):
        card = self.card
        require_organizer(card.bot, interaction, user_id=card.user_id)
        await interaction.response.defer(ephemeral=True, thinking=True)
        project = await card.bot.planner.event(card.event_id)
        if not project or entry_kind(project) != "project":
            raise UserError("Проект недоступен.")
        tasks = await open_project_tasks(card.bot, card.event_id)
        if not tasks:
            raise UserError("В проекте нет открытых задач.")
        users, roles = selection(interaction, self.recipient.values)
        role_id = next(iter(roles), None)
        assignees_only = not (users or roles)
        if role_id:
            role = interaction.guild.get_role(role_id)
            if role is None:
                raise UserError("Роль больше недоступна.")
            users = sorted({member.id for member in role.members if not member.bot})
        elif assignees_only:
            users = sorted({uid for task in tasks for uid in audience_ids(interaction.guild, task)})
            if not users:
                raise UserError(
                    "У открытых задач пока нет ответственных. Выбери роль или участника."
                )
        data = {
            "source": "project",
            "id": card.event_id,
            "audience_role": role_id,
            "assignees_only": assignees_only,
        }
        audience = " ".join(f"<@{uid}>" for uid in users[:50])
        await preview(
            interaction,
            card.bot,
            [("dm", uid, data) for uid in users],
            f"Проект #{card.event_id} · **{escaped(project['title'])}**\n"
            f"Открытых задач · {len(tasks)}\n"
            f"Каждый получит все задачи, открытые на момент отправки. ЛС · {len(users)}\n"
            f"{audience}",
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class TaskNotice(discord.ui.Modal, title="Уведомить о задаче"):
    def __init__(self, card):
        super().__init__(timeout=600)
        self.card = card
        self.recipients = discord.ui.UserSelect(min_values=0, max_values=25, required=False)
        self.channel = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0,
            required=False,
        )
        self.add_item(
            discord.ui.Label(text="Назначенные участники для ЛС", component=self.recipients)
        )
        self.add_item(discord.ui.Label(text="Канал для сообщения", component=self.channel))

    async def on_submit(self, interaction):
        card = self.card
        require_organizer(card.bot, interaction, user_id=card.user_id)
        await interaction.response.defer(ephemeral=True)
        task = await card.load_task()
        data = {"source": "task", "id": task["id"]}
        users = sorted({user.id for user in self.recipients.values})
        if set(users) - set(audience_ids(interaction.guild, task)):
            raise UserError("ЛС можно отправить только текущим ответственным.")
        targets = [("dm", user, data) for user in users]
        chan = selected_channel(self.channel)
        if chan:
            channel, _ = destination(interaction.guild, chan, actor=interaction.user)
            if task["side"] == "ADM" and not staff_channel(
                interaction.guild, channel, card.bot.config.organizer_role_id
            ):
                raise UserError("Для задачи ADM нужен закрытый канал организаторов.")
            targets.append(("channel", chan, data))
        audience = " ".join(f"<@{uid}>" for uid in users)
        if chan:
            audience += f" <#{chan}>"
        await preview(
            interaction,
            card.bot,
            targets,
            f"Задача #{task['id']} · {escaped(task['title'])}\nПолучатели · {audience}",
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


class TaskNoticeDM(discord.ui.Modal, title="Уведомить о задаче"):
    recipients = discord.ui.TextInput(
        label="ID назначенных участников через пробел",
        placeholder="Например, 123456789012345678",
        max_length=540,
        required=False,
    )
    channel = discord.ui.TextInput(
        label="ID канала",
        placeholder="Скопируй ID текстового канала из Discord",
        max_length=19,
        required=False,
    )

    def __init__(self, card):
        super().__init__(timeout=600)
        self.card = card

    async def on_submit(self, interaction):
        card = self.card
        task = await card.admin_check(interaction)
        users = str(self.recipients).split()
        channel = str(self.channel).strip()
        values = users + [channel] if channel else users
        if len(users) > 25 or any(
            not v.isascii() or not v.isdecimal() or not 0 < int(v) < 2**63 for v in values
        ):
            raise UserError("Укажи действительные ID и не больше 25 участников.")
        ids = sorted(set(map(int, users)))
        if not set(ids) <= set(audience_ids(card.bot.get_guild(card.guild_id), task)):
            raise UserError("ЛС можно отправить только текущим ответственным.")
        data = {"source": "task", "id": task["id"]}
        targets = [("dm", uid, data) for uid in ids]
        if channel:
            guild = card.bot.get_guild(card.guild_id)
            actor = await verified_member(guild, card.user_id)
            dest, _ = destination(guild, int(channel), actor=actor)
            if task["side"] == "ADM" and not staff_channel(
                guild, dest, card.bot.config.organizer_role_id
            ):
                raise UserError("Для задачи ADM нужен закрытый канал организаторов.")
            targets.append(("channel", dest.id, data))
        audience = " ".join(f"<@{uid}>" for uid in ids) + (f" <#{channel}>" if channel else "")
        await interaction.response.defer(ephemeral=True)
        await preview(
            interaction,
            card.bot,
            targets,
            f"Задача #{task['id']} · {escaped(task['title'])}\nПолучатели · {audience}",
            task_card=card,
        )

    async def on_error(self, interaction, error):
        await error_reply(interaction, error)


def install_delivery(bot, org):
    post_edit_lock = asyncio.Lock()

    @app_commands.guild_only()
    @app_commands.default_permissions()
    async def edit_from_message(interaction: discord.Interaction, message: discord.Message):
        require_organizer(bot, interaction)
        channel, _ = await publication_destination(
            bot, interaction.guild, message.channel.id, actor=interaction.user
        )
        if channel.id != interaction.channel_id:
            raise UserError("Открой меню у сообщения в исходном канале.")
        validate_post(bot, message)
        await interaction.response.send_modal(
            PostEditForm(bot, interaction.user.id, post_edit_lock, message)
        )

    if hasattr(bot, "tree"):
        bot.tree.add_command(
            app_commands.ContextMenu(name="Редактировать пост", callback=edit_from_message)
        )

    @org.command(name="пост", description="Опубликовать или править")
    @app_commands.describe(править="ID поста")
    async def post(
        interaction: discord.Interaction,
        канал: discord.TextChannel,
        текст: str,
        роль: discord.Role | None = None,
        оформить: bool = False,
        вложение: discord.Attachment | None = None,
        править: str | None = None,
    ):
        require_organizer(bot, interaction)
        if not 1 <= len(текст.strip()) <= 1800:
            raise UserError("Введи от 1 до 1800 символов.")
        await interaction.response.defer(ephemeral=True)
        if править is not None:
            raw_id = править.strip()
            if not (raw_id.isascii() and raw_id.isdecimal() and 1 <= len(raw_id) <= 20):
                raise UserError("Скопируй ID сообщения в Discord и вставь его в поле «править».")
            message_id = int(raw_id)
            if not 0 < message_id < 2**64:
                raise UserError("Укажи корректный ID сообщения.")
            if роль or вложение:
                raise UserError("Для правки укажи канал, ID сообщения и новый текст.")
            channel, _ = await publication_destination(
                bot, interaction.guild, канал.id, actor=interaction.user
            )
            message = await editable_post(bot, channel, message_id)
            await preview_post_edit(
                bot, interaction, post_edit_lock, message, текст, formatted=оформить
            )
            return
        await publication_destination(
            bot, interaction.guild, канал.id, роль.id if роль else None, actor=interaction.user
        )
        data = {
            "source": "post",
            "text": текст,
            "role": роль.id if роль else None,
            "embed": оформить,
        }
        if вложение:
            from base64 import b64encode
            from pathlib import PurePath

            if not 0 < вложение.size <= 256 * 1024 or PurePath(
                вложение.filename
            ).suffix.lower() not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".txt", ".pdf"):
                raise UserError("Допустимы изображения, PDF и TXT до 256 КиБ.")
            raw = await вложение.read()
            if not raw or len(raw) > 256 * 1024:
                raise UserError("Размер файла превышает лимит.")
            suffix = PurePath(вложение.filename).suffix.casefold()
            if suffix == ".pdf" and not raw.startswith(b"%PDF-"):
                raise UserError("Файл не похож на PDF.")
            if suffix == ".txt":
                try:
                    raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise UserError("Текстовое вложение должно быть в UTF-8.") from exc
            data.update(
                attachment=b64encode(raw).decode(), filename=PurePath(вложение.filename).name[:80]
            )
        await preview(
            interaction, bot, [("channel", канал.id, data)], f"Канал · <#{канал.id}>\n{текст}"
        )

    @org.command(name="рассылка", description="Текст или сводка в ЛС")
    @app_commands.rename(событие="карточка")
    @app_commands.describe(
        текст="Текст сообщения",
        событие="Событие, мит или проект",
        группа="Группа для сводки",
        задачи_участника="Чьи задачи включить",
        участник="Получатель ЛС",
        роль="Роль получателей",
        код_доставки="Код прошлой отправки",
    )
    async def broadcast(
        interaction: discord.Interaction,
        текст: app_commands.Range[str, 1, 1800] | None = None,
        событие: str | None = None,
        группа: str | None = None,
        задачи_участника: discord.Member | None = None,
        участник: discord.Member | None = None,
        роль: discord.Role | None = None,
        код_доставки: str | None = None,
    ):
        require_home(bot, interaction)
        require_organizer(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        if код_доставки:
            if any((текст, событие, группа, задачи_участника, участник, роль)):
                raise UserError("Для проверки прошлой отправки укажи только код доставки.")
            rows = await bot.db.rows(
                "SELECT status,count(*) AS n FROM deliveries "
                "WHERE operation=? AND actor_id=? GROUP BY status",
                (код_доставки, interaction.user.id),
            )
            labels = {
                "queued": "в очереди",
                "sending": "отправляется",
                "sent": "доставлено",
                "skipped": "пропущено",
                "denied": "отклонено",
                "uncertain": "не подтверждено",
                "failed": "ошибка",
            }
            await interaction.followup.send(
                "\n".join(f"{labels[r['status']]} · {r['n']}" for r in rows) or "Отчёт не найден.",
                ephemeral=True,
            )
            return
        if участник and роль:
            raise UserError("Выбери одного участника или одну роль получателей.")
        if роль and роль.id == interaction.guild.id:
            raise UserError("Для рассылки выбери отдельную роль.")
        if текст is not None:
            if (
                not текст.strip()
                or any((событие, группа, задачи_участника))
                or not (роль or участник)
            ):
                raise UserError(
                    "Для своего сообщения укажи текст и получателя. Поля сводки оставь пустыми."
                )
            members = роль.members if роль else [участник]
            ids = sorted({m.id for m in members if not m.bot})
            data = {
                "source": "post",
                "text": текст.strip(),
                "audience_role": роль.id if роль else None,
            }
            recipient = роль.mention if роль else участник.mention
            await preview(
                interaction,
                bot,
                [("dm", uid, data) for uid in ids],
                f"ЛС · {recipient} · получателей {len(ids)}\n\n{текст.strip()}",
            )
            return
        sources = [
            ("event", событие),
            ("group", группа),
            ("assigned", задачи_участника.id if задачи_участника else None),
        ]
        selected = [(name, pk) for name, pk in sources if pk is not None]
        if len(selected) != 1 or участник and роль:
            raise UserError("Выбери один источник и получателя.")
        source, pk = selected[0]
        if source != "assigned" and not (участник or роль):
            raise UserError("Кому отправить сводку? Выбери участника или роль.")
        guild = interaction.guild
        if source == "event":
            matches = await matching_events(
                bot, str(pk), include_done=event_number(str(pk).strip()) is not None
            )
            exact = [e for e in matches if str(e["id"]) == str(pk).strip().lstrip("#")]
            if not exact:
                exact = [e for e in matches if e["title"].casefold() == str(pk).strip().casefold()]
            if len(exact or matches) > 1:
                raise UserError("Найдено несколько событий. Выбери нужное из подсказок.")
            item = next(iter(exact or matches), None)
        elif source == "group":
            item = await bot.planner.group(str(pk))
        else:
            item = задачи_участника
        if not item:
            raise UserError("Источник недоступен.")
        if source in ("group", "event"):
            pk = item["id"]
        members = роль.members if роль else [участник or задачи_участника]
        if source in ("group", "event"):
            events = (
                [item]
                if source == "event"
                else await bot.planner.all_events(group_id=pk, limit=250)
            )
            is_public = any(
                e["side"] == "MEM" and e["discord_id"] and e["state"] not in ("draft", "canceled")
                for e in events
            )
        else:
            is_public = False
        users = {
            m.id
            for m in members
            if m
            and not m.bot
            and (
                staff(guild, m, bot.config.organizer_role_id)
                or is_public
                or source == "assigned"
                and m.id == pk
            )
        }
        users = sorted(users)
        data = {"source": source, "id": pk, "audience_role": роль.id if роль else None}
        source_name = (
            item["title"]
            if source == "event"
            else item["name"]
            if source == "group"
            else item.display_name
        )
        await preview(
            interaction,
            bot,
            [("dm", uid, data) for uid in users],
            f"Источник · {escaped(source_name)}\nПолучатели ЛС · {len(users)}\n"
            + " ".join(f"<@{uid}>" for uid in users[:50]),
        )

    @broadcast.autocomplete("группа")
    async def group_names(interaction, current):
        if not organizer(bot, interaction):
            return []
        rows = await bot.planner.groups()
        return [
            app_commands.Choice(name=f"#{r['id']} · {r['name']}"[:100], value=r["name"])
            for r in rows
            if group_key(current) in group_key(r["name"]) or event_number(current) == r["id"]
        ][:25]

    @broadcast.autocomplete("событие")
    async def event_names(interaction, current):
        if not organizer(bot, interaction):
            return []
        return [
            app_commands.Choice(
                name=f"{ENTRY_NAMES[entry_kind(r)].capitalize()} #{r['id']} · {r['title']}"[:100],
                value=str(r["id"]),
            )
            for r in (await matching_events(bot, current))[:25]
        ]
