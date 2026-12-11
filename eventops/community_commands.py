import re

import discord
from discord import app_commands

from .access import organizer, require_home, require_owner
from .attendance import ATTENDANCE_LABELS, reputation_text
from .community import postable_channel
from .community_ui import (
    PAGE,
    BalanceEdit,
    CommunityView,
    DebugAttendance,
    ProfileView,
    ReputationView,
    open_attendance,
    require_staff,
)
from .domain import UserError, group_key
from .profiles import (
    ACHIEVEMENT_LIMIT,
    CONTRIBUTIONS,
    KUDOS_LIMIT,
    NAME_LIMIT,
    STORY_LIMIT,
    checked_emoji,
)
from .ui import consume_confirmation


def require_human(member):
    if member.bot:
        raise UserError("Выбери участника сервера.")


# Positive IDs are catalog achievements; negative IDs identify participation awards in profiles.
AWARDS = """
    SELECT id,name,name_key AS search,emoji FROM achievements
    UNION ALL SELECT -e.id,e.title,e.title,'🎟️' FROM events e WHERE e.archived=0
    AND EXISTS (SELECT 1 FROM attendance a WHERE a.event_id=e.id AND a.status='present')
    AND EXISTS (SELECT 1 FROM event_groups m JOIN groups g ON g.id=m.group_id
                WHERE m.event_id=e.id AND g.side='MEM' AND g.archived=0)
"""


class AchievementHolders(CommunityView):
    def __init__(self, bot, actor, award):
        super().__init__(bot, actor, organizer=True)
        self.award = award

    async def render(self):
        award = await self.bot.db.one(f"SELECT * FROM ({AWARDS}) WHERE id=?", (self.award,))
        if not award:
            raise UserError("Ачивка недоступна.")
        source = (
            "achievement_grants WHERE achievement_id=?"
            if self.award > 0
            else "attendance WHERE event_id=? AND status='present'"
        )
        key = abs(self.award)
        total = (await self.bot.db.one(f"SELECT count(*) AS n FROM {source}", (key,)))["n"]
        pages = max(1, (total + PAGE - 1) // PAGE)
        self.page = min(self.page, pages - 1)
        rows = await self.bot.db.rows(
            f"SELECT user_id FROM {source} ORDER BY user_id LIMIT ? OFFSET ?",
            (key, PAGE, self.page * PAGE),
        )
        self.clear_items()
        if total > PAGE:
            self.pager(total)
        embed = discord.Embed(
            title=f"{award['emoji']} {award['name']}",
            description="\n".join(f"<@{r['user_id']}>" for r in rows) or "Пока никто не получил.",
        )
        embed.set_footer(text=f"Участников: {total} · Страница {self.page + 1}/{pages}")
        return embed


class StarConfirmation(CommunityView):
    def __init__(self, bot, actor, recipient, message):
        super().__init__(bot, actor)
        self.recipient = recipient
        self.message = message

    async def claim(self, interaction):
        await self.check(interaction)
        require_home(self.bot, interaction)
        return await consume_confirmation(self, interaction)

    @discord.ui.button(label="Подарить звезду", emoji="⭐", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        if not await self.claim(interaction):
            return
        from .access import verified_member

        if not await verified_member(interaction.guild, self.recipient):
            raise UserError("Участник больше недоступен на сервере.")
        await self.bot.community.profiles.star(self.recipient, self.user_id, self.message)
        self.stop()
        await interaction.edit_original_response(content="⭐ Звезда подарена.", view=None)

    @discord.ui.button(label="Отмена")
    async def cancel(self, interaction, button):
        if await self.claim(interaction):
            await interaction.edit_original_response(content="Отправка отменена.", view=None)


def install_community_commands(bot, org, event, service):
    profile = app_commands.Group(name="профиль", description="Профили и репутация участников")
    achievement = app_commands.Group(name="ачивка", description="Конструктор достижений")
    reputation = app_commands.Group(name="репутация", description="Репутация, явка и ограничения")
    moderation = app_commands.Group(name="репутация", description="Модерация явки и репутации")

    async def contribution_options(current, *, include_player=False, custom=True):
        legacy = await bot.db.rows(
            "SELECT kind FROM event_credits UNION SELECT kind FROM stat_corrections"
        )
        keys = {"organizer", "other", *(row["kind"] for row in legacy)}
        if include_player:
            keys.add("player")
        else:
            keys.discard("player")
        choices = [(label, k) for k, label in CONTRIBUTIONS.items() if k in keys]
        if custom:
            choices.extend(
                (row["name"], f"type:{row['id']}")
                for row in await bot.db.rows(
                    "SELECT id,name FROM contribution_types WHERE archived=0 ORDER BY name_key"
                )
            )
        return [
            app_commands.Choice(name=label, value=k)
            for label, k in choices
            if current.casefold() in label.casefold()
        ][:25]

    @event.command(name="тест", description="Тест явки и отзывов без события")
    async def debug_attendance(interaction: discord.Interaction):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await DebugAttendance(bot, interaction.user.id, interaction.id).open(interaction)

    @event.command(name="завершить", description="Завершить и записать явку")
    async def finish(interaction: discord.Interaction, событие: int):
        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await open_attendance(bot, interaction, событие)

    @event.command(name="отзывы", description="Отзывы о событии")
    async def review_status(interaction: discord.Interaction, событие: int):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        info = await bot.community.review_info(событие)
        if not info:
            raise UserError("Событие ещё не завершено через Julian или Discord.")
        thread = f"<#{info['feedback_thread']}>" if info["feedback_thread"] else "ещё не создано"
        labels = {
            "queued": "в очереди",
            "sending": "обрабатывается",
            "sent": "готово",
            "uncertain": "Discord не подтвердил создание",
            "skipped": "пропущено",
        }
        text = (
            f"Явка · {'записана' if info['recorded_at'] is not None else 'ждёт сверки'}\n"
            f"Обсуждение · {thread}\nСтатус · {labels.get(info['status'], 'не запланировано')}\n"
            f"Принято отзывов · {info['count']} · в обсуждении {info['posted']}\n"
            f"Приглашения в ЛС · отправлено {info['invited']} · закрыты ЛС {info['closed_dm']}"
        )
        await interaction.followup.send(text, ephemeral=True)

    @event.command(name="вклад", description="Учесть вклад в событие")
    async def credit(
        interaction: discord.Interaction,
        событие: int,
        участник: discord.Member,
        роль: str,
        учесть: bool = True,
    ):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        require_human(участник)
        await interaction.response.defer(ephemeral=True)
        if (
            роль.startswith("type:")
            and роль[5:].isascii()
            and роль[5:].isdecimal()
            and len(роль[5:]) <= 18
        ):
            await bot.community.profiles.set_contribution(
                событие, участник.id, int(роль[5:]), interaction.user.id, present=учесть
            )
        else:
            await bot.community.profiles.event_credit(
                событие, участник.id, роль, interaction.user.id, present=учесть
            )
        await interaction.followup.send("Вклад в событие обновлён.", ephemeral=True)

    @service.command(name="сообщество", description="Ограничения и отзывы")
    async def configure(
        interaction: discord.Interaction,
        ограничение: discord.Role,
        обсуждения: discord.TextChannel | discord.ForumChannel,
        лог_отзывов: discord.TextChannel,
        подсказки: discord.TextChannel | None = None,
        тег_форума: str | None = None,
    ):
        require_owner(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        await bot.community.configure(
            interaction.guild, ограничение.id, обсуждения, лог_отзывов, подсказки, тег_форума
        )
        await interaction.followup.send("Настройки сообщества сохранены.", ephemeral=True)

    @service.command(name="правка_статы", description="Исправить статистику")
    async def edit_stats(
        interaction: discord.Interaction,
        событие: int,
        участник: discord.Member,
        роль: str,
        учесть: bool,
        причина: app_commands.Range[str, 1, 240],
    ):
        require_owner(bot, interaction)
        require_human(участник)
        await interaction.response.defer(ephemeral=True)
        await bot.community.profiles.correct_stat(
            событие, участник.id, роль, interaction.user.id, учесть, причина
        )
        await interaction.followup.send("Ручная правка статистики записана.", ephemeral=True)

    @credit.autocomplete("роль")
    async def suggest_credit(interaction, current):
        if not organizer(bot, interaction):
            return []
        return await contribution_options(current)

    @edit_stats.autocomplete("роль")
    async def suggest_stat(interaction, current):
        if not organizer(bot, interaction) or interaction.user.id != interaction.guild.owner_id:
            return []
        return await contribution_options(current, include_player=True, custom=False)

    @reputation.command(name="показать", description="Показать репутацию участника")
    async def public_reputation(
        interaction: discord.Interaction, участник: discord.Member | None = None
    ):
        require_home(bot, interaction)
        target = участник or interaction.user
        require_human(target)
        await interaction.response.defer(ephemeral=True)
        from .moderation import public_history

        row = await bot.roles.attendance.reputation(target.id)
        history = await public_history(bot.db, target.id)
        attachments = {}
        if len(history) > 3900:
            from io import BytesIO

            attachments["file"] = discord.File(BytesIO(history.encode("utf-8")), "violations.txt")
        await interaction.followup.send(
            f"<@{target.id}>\n{reputation_text(row)}",
            **attachments,
            embed=discord.Embed(title="Публичные нарушения", description=history[:3900])
            if history
            else None,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @moderation.command(name="список", description="Неявки и ограничения")
    async def bad_list(interaction: discord.Interaction, участник: discord.Member | None = None):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await ReputationView(bot, interaction.user.id, участник.id if участник else None).open(
            interaction
        )

    @moderation.command(name="исправить", description="Исправить явку или баланс")
    @app_commands.describe(
        событие="Номер в Julian. Для внешней встречи пропусти",
        дата="ГГГГ-ММ-ДД. Пусто — сегодня",
        причина="Для ручной явки — название встречи",
    )
    @app_commands.choices(
        отметка=[
            app_commands.Choice(name=label, value=key) for key, label in ATTENDANCE_LABELS.items()
        ]
        + [app_commands.Choice(name="Изменить баланс", value="balance")]
    )
    async def fix_attendance(
        interaction: discord.Interaction,
        участник: discord.Member,
        отметка: str,
        причина: app_commands.Range[str, 1, 240],
        событие: int | None = None,
        дата: str | None = None,
    ):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        require_human(участник)
        if отметка == "balance":
            from .moderation_ui import require_mod

            await require_mod(bot, interaction)
            if событие is not None or дата is not None:
                raise UserError("Для правки баланса оставь событие и дату пустыми.")
            form = BalanceEdit(bot, interaction.user.id, участник.id, interaction.id)
            form.reason.default = причина
            await interaction.response.send_modal(form)
            return
        if событие is not None and дата is not None:
            raise UserError("Дата нужна только для встреч без номера в Julian.")
        await interaction.response.defer(ephemeral=True)
        attendance = bot.roles.attendance
        if событие is None:
            await attendance.manual_mark(
                участник.id,
                interaction.user.id,
                отметка,
                причина,
                interaction.id,
                bot.config.timezone,
                дата,
            )
        else:
            await attendance.correct(событие, участник.id, interaction.user.id, отметка, причина)
        bot.roles.requested = True
        state = await attendance.reputation(участник.id)
        await interaction.followup.send(
            f"{ATTENDANCE_LABELS[отметка]} · <@{участник.id}>\n{reputation_text(state)}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @profile.command(name="показать", description="Мой профиль или публичная репутация участника")
    async def show(interaction: discord.Interaction, участник: discord.Member | None = None):
        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        if участник and участник.id != interaction.user.id:
            require_human(участник)
            row = await bot.roles.attendance.reputation(участник.id)
            embed = discord.Embed(
                title="Репутация участника",
                description=(
                    f"<@{участник.id}>\n{reputation_text(row)}\n\n"
                    "Полный профиль можно запросить через /профиль запросить."
                ),
                color=0xA878FF,
            )
            from .moderation import public_history

            history = await public_history(bot.db, участник.id)
            if history:
                embed.description += "\n\n" + history[:3600]
            await interaction.followup.send(embed=embed, ephemeral=True)
            return
        from .dashboard import MemberCabinet

        await MemberCabinet(bot, interaction.user.id).open(interaction)

    @profile.command(name="персонаж", description="Создать персонажа с именем и тотемом")
    async def character(
        interaction: discord.Interaction,
        имя: app_commands.Range[str, 1, NAME_LIMIT],
        тотем: app_commands.Range[str, 1, 256],
        биография: app_commands.Range[str, 0, STORY_LIMIT] = "",
    ):
        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        emoji = await checked_emoji(тотем, interaction.guild, bot)
        await bot.community.profiles.character(interaction.user.id, имя, emoji, биография)
        await interaction.followup.send("Персонаж в профиле.", ephemeral=True)

    characters = app_commands.Group(name="персонажи", description="Мои персонажи")
    characters.command(name="создать", description="Создать персонажа с именем и биографией")(
        character.callback
    )

    @characters.command(name="список", description="Открыть список своих персонажей")
    async def character_list(interaction: discord.Interaction):
        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        snapshot = await bot.community.profiles.snapshot(interaction.user.id)
        snapshot["layout"] = ["characters"]
        await ProfileView(bot, interaction.user.id, snapshot).open(interaction)

    @characters.command(name="изменить", description="Отредактировать своего персонажа")
    async def edit_character(
        interaction: discord.Interaction, персонаж: str, имя: str, тотем: str, биография: str = ""
    ):
        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        emoji = await checked_emoji(тотем, interaction.guild, bot)
        await bot.community.profiles.character(
            interaction.user.id, имя, emoji, биография, edit=персонаж
        )
        await interaction.followup.send("Персонаж обновлён.", ephemeral=True)

    @character.autocomplete("тотем")
    @characters.get_command("создать").autocomplete("тотем")
    @edit_character.autocomplete("тотем")
    async def suggest_totem(interaction: discord.Interaction, current: str):
        if interaction.guild_id != bot.config.guild_id or not interaction.guild:
            return []
        query = current.strip(" :").casefold()
        return [
            app_commands.Choice(name=f":{e.name}:", value=str(e))
            for e in interaction.guild.emojis
            if e.available and query in e.name.casefold()
        ][:25]

    @profile.command(name="убрать_персонажа", description="Удалить своего персонажа из профиля")
    async def delete_character(
        interaction: discord.Interaction,
        имя: app_commands.Range[str, 1, NAME_LIMIT],
    ):
        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        await bot.community.profiles.remove_character(interaction.user.id, имя)
        await interaction.followup.send("Персонаж убран из профиля.", ephemeral=True)

    @profile.command(
        name="запросить", description="Спросить разрешение показать чужую профиль здесь"
    )
    async def request_profile(interaction: discord.Interaction, участник: discord.Member):
        require_home(bot, interaction)
        require_human(участник)
        if not (
            postable_channel(interaction.channel, interaction.user, sending=True)
            and postable_channel(interaction.channel, участник)
        ):
            raise UserError("Выбери текстовый канал, который доступен вам обоим.")
        await interaction.response.defer(ephemeral=True)
        await bot.community.profiles.request(
            interaction.user.id, участник.id, interaction.channel_id
        )
        await interaction.followup.send(
            "Запрос в очереди на отправку в ЛС. Профиль появится здесь после согласия.",
            ephemeral=True,
        )

    @profile.command(name="звезда", description="Подарить звезду участнику после подтверждения")
    async def star(
        interaction: discord.Interaction,
        участник: discord.Member,
        подпись: app_commands.Range[str, 1, KUDOS_LIMIT],
    ):
        require_home(bot, interaction)
        require_human(участник)
        if участник.id == interaction.user.id:
            raise UserError("Выберите другого участника.")
        view = StarConfirmation(bot, interaction.user.id, участник.id, подпись)
        await interaction.response.send_message(
            f"Подарить ⭐ участнику {участник.mention}?\n"
            f"Подпись: {discord.utils.escape_markdown(подпись)}\n"
            "До пяти звёзд за последние 24 часа. Одному участнику — раз в 72 часа.",
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @profile.command(name="помощь", description="Работа с профилями участников")
    async def profile_help(interaction: discord.Interaction):
        require_home(bot, interaction)
        await interaction.response.send_message(
            "**/профиль показать** — профиль или репутация выбранного участника.\n"
            "**/персонажи список** — редактор. **/фракция мои** — приглашения.\n"
            "**/профиль поделиться** — отправить выбранные разделы после подтверждения. "
            "**/профиль запросить** — попросить разрешение показать чужой профиль.\n"
            "**/профиль звезда** — до пяти звёзд за 24 часа, одному участнику раз в 72 часа.\n"
            "Отметки о явке, назначения задач и приглашения к отзыву приходят в ЛС.",
            ephemeral=True,
        )

    @achievement.command(name="создать", description="Создать ачивку")
    async def new_achievement(
        interaction: discord.Interaction,
        название: app_commands.Range[str, 1, ACHIEVEMENT_LIMIT],
        эмодзи: app_commands.Range[str, 1, 256],
    ):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        icon = await checked_emoji(эмодзи, interaction.guild, bot)
        await bot.community.profiles.achievement(название, icon, interaction.user.id)
        await interaction.followup.send(
            "Ачивка готова. Выдай её через /с ачивка выдать.", ephemeral=True
        )

    @achievement.command(name="выдать", description="Выдать ачивку")
    @app_commands.describe(участник="Один получатель. Оставь пустым для выбора нескольких.")
    async def grant(
        interaction: discord.Interaction,
        название: app_commands.Range[str, 1, ACHIEVEMENT_LIMIT],
        участник: discord.Member | None = None,
    ):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        if участник is None:
            from .dashboard import AchievementGrant

            award = await bot.db.one(
                "SELECT id,name FROM achievements WHERE name_key=? AND archived=0",
                (group_key(название),),
            )
            if not award:
                raise UserError("Выбери ачивку из каталога.")
            await interaction.response.send_modal(AchievementGrant(bot, interaction.user.id, award))
            return
        require_human(участник)
        await interaction.response.defer(ephemeral=True)
        await bot.community.profiles.grant(название, участник.id, interaction.user.id)
        await interaction.followup.send("Ачивка в профиле участника.", ephemeral=True)

    @achievement.command(name="участники", description="Кто получил ачивку")
    @app_commands.describe(ачивка="Название или выбор из списка")
    async def holders(interaction: discord.Interaction, ачивка: str):
        require_home(bot, interaction)
        await require_staff(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        if re.fullmatch(r"#-?[0-9]{1,18}", ачивка):
            award_id = int(ачивка[1:])
        else:
            matches = await bot.db.rows(
                f"SELECT id FROM ({AWARDS}) WHERE search=? OR name=? LIMIT 2",
                (group_key(ачивка), ачивка),
            )
            if len(matches) != 1:
                raise UserError("Выбери ачивку из подсказок по названию.")
            award_id = matches[0]["id"]
        await AchievementHolders(bot, interaction.user.id, award_id).open(interaction)

    @holders.autocomplete("ачивка")
    async def holder_options(interaction, current):
        try:
            require_home(bot, interaction)
            await require_staff(bot, interaction)
        except UserError:
            return []
        rows = await bot.db.rows(
            f"SELECT * FROM ({AWARDS}) WHERE instr(search,?) OR instr(name,?) "
            "ORDER BY name,id LIMIT 25",
            (group_key(current), current),
        )
        return [
            app_commands.Choice(
                name=f"{r['emoji']} {r['name'][:72]} · #{abs(r['id'])}"[:100], value=f"#{r['id']}"
            )
            for r in rows
        ]

    @grant.autocomplete("название")
    async def achievement_names(interaction, current):
        try:
            require_home(bot, interaction)
            await require_staff(bot, interaction)
        except UserError:
            return []
        rows = await bot.db.rows(
            "SELECT name,emoji FROM achievements "
            "WHERE archived=0 AND instr(name_key,?)>0 ORDER BY name_key LIMIT 25",
            (current.casefold().strip(),),
        )
        return [
            app_commands.Choice(name=f"{row['emoji']} {row['name']}"[:100], value=row["name"])
            for row in rows
        ]

    characters.command(name="удалить", description="Удалить своего персонажа")(
        delete_character.callback
    )
    from .players import install_profile_constructor

    install_profile_constructor(bot, profile)

    @bot.tree.command(name="ачивки", description="Мои ачивки и звёзды")
    async def my_achievements(interaction: discord.Interaction):
        require_home(bot, interaction)
        await interaction.response.defer(ephemeral=True)
        from .profile_layout import select_fields

        snapshot = await bot.community.profiles.snapshot(interaction.user.id)
        await ProfileView(
            bot, interaction.user.id, select_fields(snapshot, [("ачивки", []), ("звёзды", [])])
        ).open(interaction)

    for group in (achievement, moderation):
        org.add_command(group)
    for group in (profile, reputation, characters):
        bot.tree.add_command(group)
