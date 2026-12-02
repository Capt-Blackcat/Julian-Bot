"""Подготовка обсуждения отзывов и повторная постановка безопасных доставок."""

import discord

from .community import forum_tag, private_log
from .community_db import enqueue
from .domain import UserError, clean_entry, fetch_one, record_change, require_event
from .ui import SafeView, escaped, require_organizer


def validate_channels(guild, bot, channel, history, tag):
    public = guild.get_channel(channel)
    if not isinstance(public, (discord.ForumChannel, discord.TextChannel)):
        raise UserError("Выбери текстовый канал или форум.")
    if history and (
        history == channel
        or not private_log(guild, guild.get_channel(history), bot.config.organizer_role_id)
    ):
        raise UserError("Лог отзывов должен быть в отдельном закрытом канале.")
    perms = public.permissions_for(guild.me)
    can_create = (
        perms.send_messages
        if isinstance(public, discord.ForumChannel)
        else perms.create_public_threads
    )
    if not (perms.view_channel and can_create and perms.send_messages_in_threads):
        raise UserError("Julian нужны права открыть обсуждение и отправлять в него сообщения.")
    return forum_tag(public, str(tag) if tag else None)


class FeedbackSetupConfirm(SafeView):
    def __init__(self, bot, user, event_id, values):
        super().__init__(bot, user)
        self.event_id, self.values = event_id, values

    @discord.ui.button(label="Подтвердить рассылку отзывов", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        channel, history, tag, anonymous, comment, topic = self.values
        validate_channels(interaction.guild, self.bot, channel, history, tag)
        await interaction.response.defer()
        async with self.bot.db.transaction() as conn:
            event = await require_event(conn, self.event_id)
            roll = await fetch_one(
                conn,
                "SELECT recorded_at,feedback_thread FROM event_closures WHERE event_id=?",
                (self.event_id,),
            )
            if event["side"] != "MEM" or not roll or roll["recorded_at"] is None:
                raise UserError("Сначала запиши явку по завершённому событию MEM.")
            job = await fetch_one(
                conn, "SELECT status FROM jobs WHERE key=?", (f"review-setup:{self.event_id}",)
            )
            if roll["feedback_thread"] or job and job["status"] in ("sent", "sending", "uncertain"):
                raise UserError("Рассылка уже обрабатывается или требует ручной сверки.")
            if await fetch_one(
                conn, "SELECT event_id FROM feedback_config WHERE event_id=?", (self.event_id,)
            ):
                raise UserError("Настройки уже подтверждены. Открой новую проверку доставки.")
            await conn.execute(
                "INSERT INTO feedback_config(event_id,channel,history,tag,anonymous,"
                "comment_required,approved_by,topic) VALUES(?,?,?,?,?,?,?,?)",
                (
                    self.event_id,
                    channel,
                    history,
                    tag,
                    int(anonymous),
                    int(comment),
                    self.user_id,
                    topic,
                ),
            )
            await enqueue(conn, f"review-setup:{self.event_id}", "review_setup", self.event_id)
            await conn.execute(
                "UPDATE jobs SET status='queued',retry_at=0,attempts=0 WHERE key=?",
                (f"review-setup:{self.event_id}",),
            )
            await record_change(
                conn,
                self.user_id,
                "publish",
                "feedback.approve",
                "event",
                self.event_id,
                {"discussion": channel, "private_log": history},
            )
        await interaction.edit_original_response(
            content="Обсуждение и приглашения в очереди.", view=None
        )
        self.stop()


class FeedbackTemplate(discord.ui.Modal, title="Шаблон отзывов"):
    channel = discord.ui.TextInput(label="ID канала или форума", max_length=19)
    history = discord.ui.TextInput(
        label="ID закрытого лога или пусто для ЛС", max_length=19, required=False
    )
    tag = discord.ui.TextInput(label="Тег форума", max_length=100, required=False)
    topic = discord.ui.TextInput(
        label="Заголовок или пусто для названия события", max_length=100, required=False
    )
    flags = discord.ui.TextInput(
        label="Анонимность и обязательный комментарий",
        default="да нет",
        placeholder="Да Нет",
        max_length=12,
    )

    def __init__(self, bot, user):
        super().__init__(timeout=600)
        self.bot, self.user = bot, user

    async def on_submit(self, interaction):
        from .access import require_owner

        require_owner(self.bot, interaction)
        if interaction.user.id != self.user:
            raise UserError("Открой собственную настройку.")
        channel, history = str(self.channel).strip(), str(self.history).strip()
        if (
            not channel.isascii()
            or not channel.isdecimal()
            or history
            and (not history.isascii() or not history.isdecimal())
        ):
            raise UserError("Укажи числовые ID каналов.")
        flags = str(self.flags).lower().split()
        if len(flags) != 2 or set(flags) - {"да", "нет"}:
            raise UserError("Для каждого флага напиши да или нет.")
        channel, history = int(channel), int(history) if history else None
        tag = forum_tag(interaction.guild.get_channel(channel), str(self.tag).strip() or None)
        validate_channels(interaction.guild, self.bot, channel, history, tag.id if tag else None)
        await interaction.response.defer(ephemeral=True)
        async with self.bot.db.transaction() as conn:
            await conn.execute(
                "INSERT INTO feedback_template VALUES(1,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET channel=excluded.channel,"
                "history=excluded.history,tag=excluded.tag,topic=excluded.topic,"
                "anonymous=excluded.anonymous,comment_required=excluded.comment_required",
                (
                    channel,
                    history,
                    tag.id if tag else None,
                    str(self.topic).strip() or None,
                    int(flags[0] == "да"),
                    int(flags[1] == "да"),
                ),
            )
            await record_change(
                conn,
                self.user,
                "settings",
                "feedback.template",
                "guild",
                interaction.guild_id,
                {"discussion": channel, "history": history},
            )
        await interaction.followup.send(
            "Шаблон сохранён. Он применяется после сверки явки.", ephemeral=True
        )

    async def on_error(self, interaction, error):
        from .ui import error_reply

        await error_reply(interaction, error)


class SettingsMenu(SafeView):
    @discord.ui.button(label="Шаблон отзывов")
    async def feedback(self, interaction, button):
        from .access import require_owner

        require_owner(self.bot, interaction)
        if interaction.user.id != self.user_id:
            raise UserError("Открой собственную настройку.")
        await interaction.response.send_modal(FeedbackTemplate(self.bot, self.user_id))

    @discord.ui.button(label="Диагностика")
    async def diagnostics(self, interaction, button):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        await interaction.response.send_message(
            "Открой /орг диагностика для статуса, очередей и хранения. "
            "Группы и напоминания настраиваются через /орг группы, "
            "ручная сверка через /сервис сверить.",
            ephemeral=True,
        )


def install_feedback_setup(bot, org):
    @org.command(
        name="отзывы", description="Настроить обсуждение и рассылку форм после сверки явки"
    )
    async def configure(
        interaction: discord.Interaction,
        событие: int,
        обсуждение: discord.TextChannel | discord.ForumChannel | None = None,
        закрытый_лог: discord.TextChannel | None = None,
        тег: str | None = None,
        заголовок: str | None = None,
        анонимно: bool = True,
        комментарий: bool = False,
        повторить: bool = False,
    ):
        require_organizer(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        event = await bot.planner.event(событие)
        info = await bot.community.review_info(событие)
        if not event or event["side"] != "MEM" or not info:
            raise UserError("Подходит завершённое событие MEM со сверкой явки.")
        if повторить:
            async with bot.db.transaction() as conn:
                count = await conn.execute(
                    "UPDATE jobs SET status='queued',retry_at=0,attempts=0 "
                    "WHERE status='blocked' AND "
                    "((kind='review_setup' AND subject_id=?) OR "
                    "(kind IN ('review_log','review_post') AND subject_id IN "
                    "(SELECT id FROM feedback WHERE event_id=?)))",
                    (событие, событие),
                )
                if count.rowcount:
                    await record_change(
                        conn,
                        interaction.user.id,
                        "publish",
                        "feedback.retry",
                        "event",
                        событие,
                        {"deliveries": count.rowcount},
                    )
            await interaction.followup.send(
                f"Снова в очереди · {count.rowcount}. Неопределённые отправки проверь вручную.",
                ephemeral=True,
            )
            return
        if обсуждение is None:
            counts = await bot.db.one(
                "SELECT count(*) AS n FROM attendance WHERE event_id=? AND status='present'",
                (событие,),
            )
            await interaction.followup.send(
                f"Состояние · {info['status'] or 'ожидает настройки'} · "
                f"явка {counts['n']} · отзывы {info['count']} · опубликовано {info['posted']}.",
                ephemeral=True,
            )
            return
        history = закрытый_лог.id if закрытый_лог else None
        tag = forum_tag(обсуждение, тег)
        validate_channels(interaction.guild, bot, обсуждение.id, history, tag.id if tag else None)
        topic = clean_entry(заголовок, 100, "Заголовок") if заголовок else None
        await interaction.followup.send(
            f"Событие #{событие} · {escaped(event['title'])}\n"
            f"Обсуждение · <#{обсуждение.id}>. Лог · "
            + (f"<#{history}>" if history else "ЛС уполномоченному организатору"),
            view=FeedbackSetupConfirm(
                bot,
                interaction.user.id,
                событие,
                (обсуждение.id, history, tag.id if tag else None, анонимно, комментарий, topic),
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
