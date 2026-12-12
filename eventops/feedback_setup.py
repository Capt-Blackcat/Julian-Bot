"""Подготовка обсуждения отзывов и повторная постановка безопасных доставок."""

import json

import discord

from .access import require_setup
from .community import forum_tag, private_log
from .community_db import enqueue
from .domain import UserError, fetch_one, record_change, require_event
from .select_search import SearchableSelect
from .ui import SafeView, consume_confirmation, escaped, require_organizer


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
        if not await consume_confirmation(self, interaction):
            return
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


class CriteriaForm(discord.ui.Modal, title="Пункты для оценки"):
    def __init__(self, bot, actor, criteria):
        super().__init__(timeout=600)
        self.bot, self.actor = bot, actor
        self.names = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=230,
            placeholder="Качество материалов\nОрганизация",
            default="\n".join(criteria) or None,
        )
        self.add_item(
            discord.ui.Label(
                text="Что участники будут оценивать?",
                component=self.names,
                description="До пяти названий, каждое с новой строки. Пусто — только комментарий.",
            )
        )

    @classmethod
    async def build(cls, wizard):
        row = await wizard.bot.db.one("SELECT review_criteria FROM instance WHERE id=1")
        return cls(wizard.bot, wizard.user_id, json.loads(row["review_criteria"]))

    async def on_submit(self, interaction):
        require_setup(self.bot, interaction)
        if interaction.user.id != self.actor:
            raise UserError("Открой собственную настройку.")
        names = [name.strip() for name in str(self.names).splitlines() if name.strip()]
        if (
            len(names) > 5
            or any(len(name) > 45 for name in names)
            or len({n.casefold() for n in names}) != len(names)
        ):
            raise UserError("Укажи до пяти разных названий длиной до 45 символов.")
        async with self.bot.db.transaction() as conn:
            require_setup(self.bot, interaction)
            await conn.execute(
                "UPDATE instance SET review_criteria=? WHERE id=1",
                (json.dumps(names, ensure_ascii=False),),
            )
            await record_change(
                conn,
                self.actor,
                "settings",
                "feedback.criteria",
                "guild",
                interaction.guild_id,
                {"criteria": names},
            )
        await interaction.response.send_message(
            "Пункты сохранены для новых обсуждений.", ephemeral=True
        )

    async def on_error(self, interaction, error):
        from .ui import error_reply

        await error_reply(interaction, error)


class TemplateTag(SafeView):
    def __init__(self, form, channel, history):
        super().__init__(form.bot, form.user, private=False)
        options = [
            discord.SelectOption(label=t.name, value=str(t.id), default=t.id == form.old_tag)
            for t in channel.available_tags
        ]
        if not channel.flags.require_tag:
            options.insert(0, discord.SelectOption(label="Без тега", value="none"))
        select = SearchableSelect(placeholder="Выбери тег для новых обсуждений", options=options)

        async def submit(interaction):
            form.check(interaction)
            tag = select.values[0]
            await interaction.response.defer()
            await form.save(interaction, channel.id, history, int(tag) if tag != "none" else None)
            await interaction.edit_original_response(content="Тег сохранён.", view=None)
            self.stop()

        select.callback = submit
        self.add_item(select)


class FeedbackTemplate(discord.ui.Modal, title="Где собирать отзывы"):
    def __init__(self, bot, user, saved):
        super().__init__(timeout=600)
        from .setup_wizard import channel_select

        self.bot, self.user, self.old_tag = bot, user, saved.get("tag")
        self.channel = channel_select(
            [discord.ChannelType.text, discord.ChannelType.forum],
            saved.get("channel"),
            required=True,
        )
        self.history = channel_select([discord.ChannelType.text], saved.get("history"))
        self.anonymous = discord.ui.Checkbox(default=bool(saved.get("anonymous", True)))
        self.comment = discord.ui.Checkbox(default=bool(saved.get("comment_required", False)))
        for title, control, hint in (
            (
                "Канал или форум для отзывов",
                self.channel,
                "Начните вводить название. Здесь появится обсуждение события.",
            ),
            (
                "Закрытый канал для организаторов",
                self.history,
                "Оставьте пустым, чтобы отправлять журнал организатору в ЛС.",
            ),
            (
                "Скрывать имя автора по умолчанию",
                self.anonymous,
                "Участник сможет изменить этот выбор перед отправкой.",
            ),
            ("Требовать текст комментария", self.comment, "Поле комментария доступно всегда."),
        ):
            self.add_item(discord.ui.Label(text=title, component=control, description=hint))

    @classmethod
    async def build(cls, wizard):
        saved = await wizard.bot.db.one("SELECT * FROM feedback_template WHERE id=1")
        if saved is None:
            saved = await wizard.bot.db.one(
                "SELECT feedback_channel AS channel,feedback_log AS history,forum_tag AS tag "
                "FROM settings WHERE id=1"
            )
        return cls(wizard.bot, wizard.user_id, saved or {})

    def check(self, interaction):
        require_setup(self.bot, interaction)
        if interaction.user.id != self.user:
            raise UserError("Открой собственную настройку.")

    async def on_submit(self, interaction):
        from .ui import selected_channel

        self.check(interaction)
        channel = interaction.guild.get_channel(selected_channel(self.channel))
        history = selected_channel(self.history)
        if isinstance(channel, discord.ForumChannel) and channel.available_tags:
            if not channel.flags.require_tag:
                await interaction.response.defer(ephemeral=True)
                retained = (
                    self.old_tag
                    if any(t.id == self.old_tag for t in channel.available_tags)
                    else None
                )
                await self.save(interaction, channel.id, history, retained)
                await interaction.followup.send(
                    "При желании выберите тег форума.",
                    view=TemplateTag(self, channel, history),
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                "Какой тег присваивать обсуждению?",
                view=TemplateTag(self, channel, history),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        await self.save(interaction, selected_channel(self.channel), history, None)

    async def save(self, interaction, channel, history, tag_id):
        self.check(interaction)
        validate_channels(interaction.guild, self.bot, channel, history, tag_id)
        async with self.bot.db.transaction() as conn:
            self.check(interaction)
            await conn.execute(
                "INSERT INTO feedback_template VALUES(1,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET channel=excluded.channel,"
                "history=excluded.history,tag=excluded.tag,topic=excluded.topic,"
                "anonymous=excluded.anonymous,comment_required=excluded.comment_required",
                (
                    channel,
                    history,
                    tag_id,
                    None,
                    int(self.anonymous.value),
                    int(self.comment.value),
                ),
            )
            await conn.execute(
                "UPDATE jobs SET status='queued',retry_at=0,attempts=0 "
                "WHERE kind='review_setup' AND status IN ('blocked','queued') "
                "AND subject_id IN (SELECT event_id FROM event_closures WHERE recorded_at IS "
                "NOT NULL "
                "AND feedback_thread IS NULL AND closed_at+(SELECT feedback_days FROM "
                "instance)*86400>unixepoch())"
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
        notice = "Шаблон сохранён. Он применяется после сверки явки."
        if history:
            perms = interaction.guild.get_channel(history).permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                notice += (
                    " Для отправки журнала разрешите Julian видеть канал, "
                    "отправлять сообщения и встраивать ссылки."
                )
        await interaction.followup.send(notice, ephemeral=True)

    async def on_error(self, interaction, error):
        from .ui import error_reply

        await error_reply(interaction, error)


class EventFeedbackForm(FeedbackTemplate):
    def __init__(self, view, saved):
        super().__init__(view.bot, view.user_id, saved)
        self.view = view

    def check(self, interaction):
        require_organizer(self.bot, interaction, user_id=self.user)

    async def save(self, interaction, channel, history, tag_id):
        self.check(interaction)
        validate_channels(interaction.guild, self.bot, channel, history, tag_id)
        await interaction.followup.send(
            f"Запустить отзывы в <#{channel}>?",
            view=FeedbackSetupConfirm(
                self.bot,
                self.user,
                self.view.event_id,
                (channel, history, tag_id, self.anonymous.value, self.comment.value, None),
            ),
            ephemeral=True,
        )


class EventFeedbackView(SafeView):
    def __init__(self, parent):
        super().__init__(parent.bot, parent.user_id)
        self.parent = parent
        self.event_id = parent.event_id

    async def render(self):
        from .community import review_scores
        from .ui import add_back_button

        event = await self.bot.planner.event(self.event_id)
        if not event or event["side"] != "MEM":
            raise UserError("Отзывы доступны для события MEM.")
        info = await self.bot.community.review_info(self.event_id)
        embed = discord.Embed(title=f"Отзывы · {event['title']}"[:256], color=0xA878FF)
        self.clear_items()
        add_back_button(self, self.parent, label="К событию", row=2)
        if not info or info["recorded_at"] is None:
            embed.description = "Сначала заверши событие и запиши явку."
            return embed
        thread = f"<#{info['feedback_thread']}>" if info["feedback_thread"] else "ещё не создано"
        embed.description = (
            f"Обсуждение · {thread}\n"
            f"Принято отзывов · {info['count']} · опубликовано {info['posted']}\n"
            f"Приглашения в ЛС · отправлено {info['invited']} · закрыты ЛС {info['closed_dm']}"
        )
        scores = {}
        for row in await self.bot.db.rows(
            "SELECT ratings FROM feedback WHERE event_id=?", (self.event_id,)
        ):
            for label, rating in review_scores(row["ratings"]).items():
                scores.setdefault(label, []).append(rating)
        if scores:
            embed.add_field(
                name="Средние оценки",
                value="\n".join(
                    f"{escaped(label)} · **{sum(values) / len(values):.1f}/5**"
                    for label, values in scores.items()
                )[:1024],
            )
        retry = discord.ui.Button(label="Повторить сбои", emoji="🔁", row=0)
        retry.callback = self.retry
        self.add_item(retry)
        if not info["feedback_thread"] and info["status"] not in ("sending", "sent", "uncertain"):
            button = discord.ui.Button(label="Настроить сбор", emoji="⚙️", row=0)
            button.callback = self.configure
            self.add_item(button)
        return embed

    async def configure(self, interaction):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        saved = await self.bot.db.one("SELECT * FROM feedback_template WHERE id=1") or {}
        await interaction.response.send_modal(EventFeedbackForm(self, saved))

    async def retry(self, interaction):
        require_organizer(self.bot, interaction, user_id=self.user_id)
        await interaction.response.defer(ephemeral=True)
        bot, событие = self.bot, self.event_id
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
