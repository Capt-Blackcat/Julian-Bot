"""Detailed cards for authorized notification recipients."""

import discord

from .domain import EVENT_STATES, TASK_STATE_LABELS, task_code, task_stage
from .ui import display_groups, display_people, escaped


def date(value):
    return f"<t:{value}:F>" if value is not None else "Не задано"


def task_notice(task, *, show_context, assigner=None):
    code = task_code(task, task["side"])
    embed = discord.Embed(
        title=f"{code} · {task['title']}"[:256],
        description=escaped(task["description"]) or None,
        color=0xA878FF,
    )
    embed.add_field(name="Статус", value=TASK_STATE_LABELS[task_stage(task)])
    embed.add_field(name="Дедлайн", value=date(task["deadline"]))
    if assigner:
        embed.add_field(name="Кто назначил", value=assigner)
    if task["problem"]:
        embed.add_field(name="Проблема", value=escaped(task["problem"])[:1024], inline=False)
    if show_context:
        embed.add_field(name="Карточка", value=escaped(task["event_title"]))
        embed.add_field(name="Ответственные", value=display_people(task, limit=20), inline=False)
        if task["depends_on"]:
            embed.add_field(
                name="Зависит от",
                value=f"#{task['depends_on']} · {escaped(task['dependency_title'] or '')}",
                inline=False,
            )
    if show_context:
        embed.set_footer(text=f"/с задача открыть задача:{task['id']}")
    return embed


def meeting_notice(event):
    lead = event["lead_id"] or event["creator_id"] or event["owner_id"]
    embed = discord.Embed(
        title=f"Мит {task_code(event, event['side'])} · {event['title']}"[:256],
        description=escaped(event["description"]) or None,
        color=0xA878FF,
    )
    embed.add_field(name=f"Группа {event['side']}", value=display_groups(event, 300))
    embed.add_field(name="Статус", value=EVENT_STATES[event["state"]])
    embed.add_field(name="Начало", value=date(event["starts"]))
    if not event["open_end"]:
        embed.add_field(name="Окончание", value=date(event["ends"]))
    if event["deadline"] is not None:
        embed.add_field(name="Дедлайн", value=date(event["deadline"]))
    embed.add_field(name="Организатор", value=f"<@{lead}>" if lead else "Не задан", inline=False)
    embed.add_field(name="Приглашённые", value=display_people(event, limit=20), inline=False)
    return embed
