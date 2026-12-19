"""Refresh still-open private task panels after a committed transfer."""

import logging
from weakref import WeakValueDictionary

import discord

from .access import staff, verified_member
from .domain import UserError


def track_panel(view, message):
    from .ui import TaskView
    from .workspace import MyWorkspace

    if not isinstance(message, (discord.WebhookMessage, discord.InteractionMessage)):
        return
    if not hasattr(view, "bot"):
        return
    panels = vars(view.bot).setdefault("task_panels", WeakValueDictionary())
    if isinstance(view, (TaskView, MyWorkspace)):
        view.panel_message = message
        panels[message.id] = view
    else:
        panels.pop(message.id, None)


async def refresh_panels(bot, events):
    panels = getattr(bot, "task_panels", {})
    for mid, view in list(panels.items()):
        if view.is_finished() or getattr(view, "event_id", None) not in events | {None}:
            continue
        try:
            guild = bot.get_guild(bot.config.guild_id)
            member = await verified_member(guild, view.user_id) if guild else None
            if not member or (
                getattr(view, "admin", True)
                and not staff(guild, member, bot.config.organizer_role_id)
            ):
                panels.pop(mid, None)
                continue
            if panels.get(mid) is not view or view.is_finished():
                continue
            embed = await view.render()
            if panels.get(mid) is view and not view.is_finished():
                await view.panel_message.edit(embed=embed, view=view)
        except (discord.HTTPException, UserError):
            panels.pop(mid, None)
            logging.getLogger(__name__).info("Task panel no longer available: %s", mid)
