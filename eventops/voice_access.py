"""Reconcile event venue permissions and restore only the fields Julian owns."""

import logging
from collections import defaultdict

import discord

from .reputation import policy

log = logging.getLogger(__name__)
FIELDS = ("view_channel", "connect")


def bits(overwrite):
    return tuple(getattr(overwrite, field) for field in FIELDS)


def original_bits(current, old):
    if old is None:
        return current
    return tuple(
        old[f"before_{field}"] if value == bool(old[f"applied_{field}"]) else value
        for field, value in zip(("view", "connect"), current, strict=True)
    )


async def sync_voice_access(service, guild, role, members, now):
    db = service.db
    old = {
        (r["channel_id"], r["subject_id"], r["kind"]): r
        for r in await db.rows("SELECT * FROM event_voice_overwrites")
    }
    cache = {}
    wanted = {}
    errors = set()
    if role:
        async with db.lock:
            cfg, _ = await policy(db.conn)
        events = defaultdict(list)
        for event in await db.rows(
            """SELECT id,native_channel_id FROM events WHERE archived=0 AND discord_id IS NOT NULL
               AND native_channel_id IS NOT NULL AND state NOT IN ('canceled','done')"""
        ):
            events[event["native_channel_id"]].append(event["id"])
        default = getattr(service.bot.config, "voice_channel_id", None)
        venues = set(events)
        if default:
            venues.add(default)
        approved = defaultdict(set)
        if cfg["manual_admission"]:
            for row in await db.rows("SELECT event_id,user_id FROM event_admissions"):
                approved[row["event_id"]].add(row["user_id"])
        for channel_id in venues:
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                continue
            cache[channel_id] = channel
            wanted[channel_id, role.id, "role"] = (role, False)
            entries = events[channel_id]
            for row in members:
                sanction = bool(row["blocked_until"] and row["blocked_until"] > now)
                if not sanction and not row["venue_restricted"]:
                    continue
                uid = row["user_id"]
                member = guild.get_member(uid)
                if not member or member.bot:
                    continue
                if uid == guild.owner_id or member.guild_permissions.administrator:
                    errors.add("Есть ограниченные участники с правом Administrator.")
                    continue
                key = (channel_id, uid, "member")
                personal = original_bits(bits(channel.overwrites_for(member)), old.get(key))
                may_allow = not sanction and len(entries) == 1 and uid in approved[entries[0]]
                if may_allow and False not in personal:
                    wanted[key] = (member, True)
                else:
                    # An allow from another role beats a role deny. Member denies take priority.
                    conflicting = any(personal) or any(
                        any(bits(channel.overwrites_for(other)))
                        for other in member.roles
                        if other.id not in (guild.id, role.id)
                    )
                    if conflicting:
                        wanted[key] = (member, False)

    # Revoke stale exceptions before adding new ones, then apply channel and member denies.
    keys = sorted(
        old.keys() | wanted.keys(),
        key=lambda key: (key in wanted and wanted[key][1], key[2] == "member", key),
    )
    removed = set()
    for channel_id, sid, kind in keys:
        key = (channel_id, sid, kind)
        previous = old.get(key)
        channel = cache.get(channel_id) or guild.get_channel(channel_id)
        target, allow = wanted.get(key, (None, None))
        try:
            if channel is None:
                removed.add(key)
                continue
            if target is None:
                if kind == "role":
                    target = guild.get_role(sid)
                else:
                    target = guild.get_member(sid)
                    if target is None:
                        target = await service.bot.fetch_user(sid)
                if target is None:
                    removed.add(key)
                    continue
            overwrite = channel.overwrites_for(target)
            live = bits(overwrite)
            saved = original_bits(live, previous)
            desired = saved if allow is None else (allow, allow)
            if live != desired:
                if not channel.permissions_for(guild.me).manage_roles:
                    errors.add(f"Нет права управлять доступом к <#{channel_id}>.")
                    continue
                if allow is not None:
                    await db.write(
                        """INSERT INTO event_voice_overwrites VALUES(?,?,?,?,?,?,?)
                           ON CONFLICT(channel_id,subject_id,kind) DO UPDATE SET
                           before_view=excluded.before_view,before_connect=excluded.before_connect,
                           applied_view=excluded.applied_view,applied_connect=excluded.applied_connect""",
                        (*key, *saved, *desired),
                    )
                for field, value in zip(FIELDS, desired, strict=True):
                    setattr(overwrite, field, value)
                await channel.set_permissions(
                    target,
                    overwrite=None if overwrite.is_empty() else overwrite,
                    reason="Julian: доступ к голосовым каналам событий",
                )
            if allow is None and previous:
                removed.add(key)
        except discord.NotFound:
            removed.add(key)
        except discord.HTTPException:
            errors.add(f"Discord не подтвердил права в <#{channel_id}>.")
    if removed:
        async with db.transaction() as conn:
            await conn.executemany(
                "DELETE FROM event_voice_overwrites WHERE channel_id=? AND subject_id=? AND kind=?",
                sorted(removed),
            )
    status = " ".join(sorted(errors))
    if status and status != getattr(service, "voice_access_issue", ""):
        log.warning("Event voice access: %s", status)
    service.voice_access_issue = status
