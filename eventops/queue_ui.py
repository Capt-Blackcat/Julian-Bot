"""Read-only organizer view of delivery queues and their results."""

import discord

from .select_search import SearchableSelect
from .ui import ResultsView, require_organizer

PAGE_SIZE = 8
HISTORY_SECONDS = 86400
FILTERS = {
    "open": ("В очереди", ("queued", "pending", "sending")),
    "sent": ("Доставлено", ("sent",)),
    "problems": (
        "Проблемы и пропуски",
        ("failed", "blocked", "denied", "closed_dm", "uncertain", "skipped"),
    ),
}
STATUSES = {
    "queued": "Ожидает",
    "pending": "Ожидает",
    "sending": "Отправляется",
    "sent": "Доставлено",
    "failed": "Ошибка",
    "blocked": "Заблокировано",
    "denied": "Нет доступа",
    "closed_dm": "ЛС закрыты",
    "uncertain": "Без подтверждения",
    "skipped": "Пропущено",
}


async def queue_rows(db, statuses, page):
    marks = ",".join("?" for _ in statuses)
    return await db.rows(
        f"""
        WITH queue AS (
            SELECT 'Сообщение' AS source,id,kind AS target_type,target,status,
                   retry_at,created AS ordered,operation AS ticket,
                   'deliveries' AS source_key,json_array(id) AS entry_key FROM deliveries
            UNION ALL
            SELECT 'Журнал Discord',id,'channel',channel_id,status,retry_at,created,NULL,
                   'journal_outbox',json_array(id) FROM journal_outbox
            UNION ALL
            SELECT 'Сообщество',id,NULL,NULL,status,retry_at,0,NULL,
                   'jobs',json_array(id) FROM jobs
            UNION ALL
            SELECT 'Назначение задачи',id,'dm',user_id,status,0,0,NULL,
                   'task_assignment_dm',json_array(id) FROM task_assignment_dm
            UNION ALL
            SELECT 'Анонс события',native_id,'channel',channel_id,status,next_attempt,0,NULL,
                   'event_announcements',json_array(native_id) FROM event_announcements
            UNION ALL
            SELECT 'Напоминание',subject_id,NULL,NULL,status,retry_at,due,NULL,
                   'reminder_deliveries',json_array(kind,subject_id,due,minutes)
            FROM reminder_deliveries
        )
        SELECT q.*,h.changed_at FROM queue q LEFT JOIN queue_history h
            ON h.source=q.source_key AND h.entry_key=q.entry_key
        WHERE q.status IN ({marks})
            AND (q.status IN ('queued','pending','sending')
                 OR h.changed_at>=unixepoch()-?)
        ORDER BY coalesce(h.changed_at,q.ordered) DESC,q.id DESC,q.source,
                 q.target_type,q.target,q.ticket
        LIMIT ? OFFSET ?
        """,
        (*statuses, HISTORY_SECONDS, PAGE_SIZE + 1, page * PAGE_SIZE),
    )


class DeliveryQueue(ResultsView):
    def __init__(self, bot, actor):
        super().__init__(bot, actor)
        self.filter = "open"

    async def render(self):
        title, statuses = FILTERS[self.filter]
        rows = await queue_rows(self.bot.db, statuses, self.page)
        self.clear_items()
        embed = discord.Embed(title=f"Очередь отправки · {title}", color=0xA878FF)
        for row in rows[:PAGE_SIZE]:
            destination = (
                f" · <#{row['target']}>"
                if row["target_type"] == "channel"
                else f" · ЛС <@{row['target']}>"
                if row["target_type"] == "dm"
                else ""
            )
            state = STATUSES[row["status"]]
            if row["retry_at"] and row["status"] in ("queued", "pending"):
                state += f" · повтор <t:{row['retry_at']}:R>"
            if row["ticket"]:
                state += f"\nКод отправки · \x60{row['ticket']}\x60"
            embed.add_field(
                name=f"{row['source']} #{row['id']}", value=state + destination, inline=False
            )
        if not rows:
            embed.description = "Записей с этим статусом пока нет."
        if self.filter != "open":
            embed.set_footer(text=f"Последние 24 часа · Страница {self.page + 1}")
        else:
            embed.set_footer(text=f"Активные отправки · Страница {self.page + 1}")
        picker = SearchableSelect(
            placeholder="Статус доставки",
            row=0,
            options=[
                discord.SelectOption(label=label, value=key, default=self.filter == key)
                for key, (label, _) in FILTERS.items()
            ],
        )

        async def change(interaction):
            require_organizer(self.bot, interaction, user_id=self.user_id)
            self.filter, self.page = picker.values[0], 0
            await interaction.response.edit_message(embed=await self.render(), view=self)

        picker.callback = change
        self.add_item(picker)
        self.page_controls(self.page + 1 + (len(rows) > PAGE_SIZE))
        refresh = discord.ui.Button(label="Обновить", emoji="🔄", row=1)

        async def update(interaction):
            require_organizer(self.bot, interaction, user_id=self.user_id)
            await interaction.response.edit_message(embed=await self.render(), view=self)

        refresh.callback = update
        self.add_item(refresh)
        return embed
