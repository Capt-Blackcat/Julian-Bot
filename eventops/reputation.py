"""Reputation policy, immutable awards and event admission."""

import json
import time
from dataclasses import dataclass

from .community_db import enqueue
from .domain import UserError, clean_entry, fetch_one, record_change

DAY = 86400
DEFAULT = {
    "start": 70,
    "min": 0,
    "max": 100,
    "tiers": [
        [0, "Критическая", "closed"],
        [20, "Подорванная", "approval"],
        [40, "Сомнительная", "warn"],
        [60, "Хорошая", "open"],
        [90, "Безупречная", "open"],
    ],
    "participation_cap": 9,
    "participation_days": 7,
    "absence_days": 30,
    "late_hours": 24,
    "hold_hours": 12,
    "recovery_days": 7,
    "recovery_points": 2,
    "recovery_ceiling": 70,
    "manual_admission": True,
    "notify_awards": True,
    "notify_penalties": True,
    "notify_status": True,
    "notify_hours": 12,
}
RULES = {
    "present": ("Участие", "present", 3),
    "distinction_1": ("Отличительное участие I", "distinction", 5),
    "distinction_2": ("Отличительное участие II", "distinction", 10),
    "community_1": ("Вклад в сообщество I", "community", 5),
    "community_2": ("Вклад в сообщество II", "community", 15),
    "timely": ("Своевременный отказ", "timely", 0),
    "late": ("Поздний отказ", "late", -3),
    "absent_1": ("Первая неявка", "absent_1", -10),
    "absent_2": ("Повторная неявка", "absent_2", -15),
    "absent_3": ("Систематические неявки", "absent_3", -20),
    "violation_1": ("Нарушение правил", "violation", -20),
    "violation_2": ("Повторное нарушение", "violation", -35),
    "violation_3": ("Критическое нарушение", "violation", -50),
}
TRIGGERS = {
    "present": "Явка",
    "distinction": "Отличительное участие",
    "community": "Вклад в сообщество",
    "violation": "Нарушение",
    "timely": "Своевременный отказ",
    "late": "Поздний отказ",
    "absent_1": "Первая неявка",
    "absent_2": "Вторая неявка",
    "absent_3": "Третья и последующие неявки",
}
AUTOMATIC = {"present", "timely", "late", "absent_1", "absent_2", "absent_3"}
ACCESS = {
    "open": "Свободный",
    "warn": "С предупреждением",
    "approval": "По одобрению",
    "closed": "Закрыт",
}
ICONS = ("🔴", "🟠", "🟡", "🟢", "🌟")


@dataclass(frozen=True)
class Reputation:
    score: int
    strikes: int
    blocked_until: int | None
    next_check: int | None
    name: str = "🟢 Хорошая"
    access: str = "open"
    recovery_at: int | None = None
    venue_restricted: bool = False


async def migrate_baselines(conn):
    from .attendance import calculate_reputation

    now = (await conn.execute_fetchall("SELECT migrated_at FROM reputation_policy"))[0][0]
    cfg = await fetch_one(conn, "SELECT rep_first,rep_extra,rep_max FROM instance WHERE id=1", ())
    for row in await conn.execute_fetchall("SELECT user_id,blocked_until FROM reputation_baseline"):
        uid = row["user_id"]
        marks = await conn.execute_fetchall(
            """SELECT status,happened_at,0 AS origin,event_id AS seq FROM attendance WHERE user_id=?
               UNION ALL SELECT status,happened_at,1,id FROM manual_marks WHERE user_id=?
               ORDER BY happened_at,origin,seq""",
            (uid, uid),
        )
        reset = await fetch_one(
            conn,
            "SELECT manual_until,created FROM reputation_actions "
            "WHERE user_id=? AND action='reset' "
            "ORDER BY id DESC LIMIT 1",
            (uid,),
        )
        total = await fetch_one(
            conn,
            "SELECT sum(delta) AS points FROM reputation_actions "
            "WHERE user_id=? AND action='balance'",
            (uid,),
        )
        legacy = calculate_reputation(
            marks,
            now,
            reset=reset,
            first=cfg["rep_first"],
            extra=cfg["rep_extra"],
            maximum=cfg["rep_max"],
        )
        if marks or total["points"] is not None:
            await conn.execute(
                "UPDATE reputation_baseline SET adjustment=? WHERE user_id=?",
                (legacy.score + (total["points"] or 0), uid),
            )
        restriction = legacy.blocked_until or row["blocked_until"]
        if restriction:
            await conn.execute(
                "UPDATE reputation_baseline SET blocked_until=? WHERE user_id=?", (restriction, uid)
            )


async def policy(conn):
    row = await fetch_one(conn, "SELECT * FROM reputation_policy WHERE id=1", ())
    return DEFAULT | json.loads(row["values_json"]), row


async def rules(conn, trigger=None, *, include_disabled=False):
    overrides = {
        row["key"]: dict(row)
        for row in await conn.execute_fetchall("SELECT * FROM reputation_rules ORDER BY key")
    }
    entries = {
        key: dict(key=key, name=name, trigger=kind, delta=delta, enabled=1, revision=0)
        for key, (name, kind, delta) in RULES.items()
    }
    entries.update(overrides)
    return [
        row
        for row in entries.values()
        if (row["enabled"] == 1 or include_disabled and row["enabled"] == 0)
        and (trigger is None or row["trigger"] == trigger)
    ]


def clamp(cfg, score):
    return min(cfg["max"], max(cfg["min"], score))


def tier(cfg, score):
    index = max(i for i, row in enumerate(cfg["tiers"]) if score >= row[0])
    _, name, mode = cfg["tiers"][index]
    return f"{ICONS[min(index, len(ICONS) - 1)]} {name}", mode


async def ledger_entry(
    conn,
    uid,
    actor,
    rule,
    reason,
    now,
    *,
    source=None,
    event_id=None,
    occurred=None,
    delta=None,
    reset=None,
    request_id=None,
    notify=True,
    log_to_moderation=True,
):
    if rule is None:
        return None
    cfg, _ = await policy(conn)
    await conn.execute(
        "INSERT OR IGNORE INTO reputation_baseline(user_id,adjustment,start_score) VALUES(?,0,?)",
        (uid, cfg["start"]),
    )
    amount = rule["delta"] if delta is None else delta
    if amount < 0:
        await recover(conn, uid, now if occurred is None else occurred)
    cur = await conn.execute(
        """INSERT OR IGNORE INTO reputation_actions
           (user_id,actor_id,event_id,action,reason,created,delta,request_id,
            rule_key,rule_name,source_key,occurred_at,resets_clock)
           VALUES(?,?,?,'reputation',?,?,?,?,?,?,?,?,?)""",
        (
            uid,
            actor or 0,
            event_id,
            reason,
            now,
            amount,
            request_id,
            rule["key"],
            rule["name"],
            source,
            now if occurred is None else occurred,
            int(amount < 0 if reset is None else reset),
        ),
    )
    if not cur.rowcount:
        return None
    entry_id = cur.lastrowid
    if rule["key"] != "recovery":
        await record_change(
            conn,
            actor,
            "reputation",
            "reputation.balance" if rule["key"] == "balance" else "reputation.entry",
            "member",
            uid,
            {
                "id": entry_id,
                "delta": amount,
                "rule": rule["name"],
                "reason": reason,
                "event_id": event_id,
            },
        )
        destination = await fetch_one(
            conn, "SELECT moderation_channel FROM instance WHERE id=1", ()
        )
        if log_to_moderation and destination["moderation_channel"]:
            await enqueue(
                conn,
                f"rep-log:{entry_id}",
                "reputation_log",
                entry_id,
                uid,
                channel=destination["moderation_channel"],
            )
        manual = rule["key"] in ("balance", "legacy_adjust")
        if (
            notify
            and not manual
            and amount
            and cfg["notify_awards" if amount > 0 else "notify_penalties"]
        ):
            await queue_digest(conn, uid, now, cfg)
    return entry_id


async def queue_digest(conn, uid, now, cfg):
    period = cfg["notify_hours"] * 3600
    since = now // period * period
    key = f"rep-digest:{uid}:{since}"
    await enqueue(conn, key, "reputation_digest", 0, uid, since=since, until=since + period)
    await conn.execute(
        "UPDATE jobs SET retry_at=? WHERE key=? AND status='queued' AND retry_at=0",
        (since + period, key),
    )


async def snapshot(conn, uid, now, *, proposed=0, temporary=False):
    cfg, setting = await policy(conn)
    base = await fetch_one(conn, "SELECT * FROM reputation_baseline WHERE user_id=?", (uid,))
    ledger = list(
        await conn.execute_fetchall(
            """SELECT id,rule_key,occurred_at,delta,resets_clock,source_key
           FROM reputation_actions WHERE user_id=? AND rule_key IS NOT NULL AND voided_at IS NULL
           AND occurred_at<=? ORDER BY occurred_at,id""",
            (uid, now),
        )
    )
    current = clamp(cfg, base["start_score"] + base["adjustment"] if base else cfg["start"])
    last_reset = min(now, setting["migrated_at"])
    last_recovery = last_reset
    for row in ledger:
        if row["source_key"] and row["source_key"].startswith("case-points:"):
            continue
        current = clamp(cfg, current + row["delta"])
        if row["resets_clock"]:
            last_reset = max(last_reset, row["occurred_at"])
        if row["rule_key"] == "recovery":
            last_recovery = max(last_recovery, row["occurred_at"])

    sanctions = await conn.execute_fetchall(
        """SELECT id,kind,amount,created,until,closed FROM moderation_cases
           WHERE user_id=? AND kind IN ('ban','points','warning')""",
        (uid,),
    )
    active_points = 0
    pauses, blocks, future = [], [], []
    for case in sanctions:
        end = min((v for v in (case["until"], case["closed"]) if v is not None), default=None)
        if (case["kind"] != "warning" or case["until"]) and (end is None or end > case["created"]):
            pauses.append((case["created"], end))
        if end is not None and end <= now:
            continue
        if case["kind"] == "ban" and end:
            blocks.append(end)
        if case["kind"] == "points":
            active_points += case["amount"]
        if end:
            future.append(end)
    resets = list(
        await conn.execute_fetchall(
            """SELECT created,manual_until FROM reputation_actions WHERE user_id=?
           AND action='reset' AND source_key='live-reset' AND created<=?
           ORDER BY created,id""",
            (uid, now),
        )
    )
    legacy_end = base["blocked_until"] if base else None
    if legacy_end:
        end = min(legacy_end, resets[0]["created"]) if resets else legacy_end
        if end > setting["migrated_at"]:
            pauses.append((setting["migrated_at"], end))
    for pos, reset in enumerate(resets):
        end = reset["manual_until"]
        if end and pos + 1 < len(resets):
            end = min(end, resets[pos + 1]["created"])
        if end and end > reset["created"]:
            pauses.append((reset["created"], end))
    manual_end = resets[-1]["manual_until"] if resets else legacy_end
    if manual_end and manual_end > now:
        blocks.append(manual_end)
        future.append(manual_end)
    absences = await fetch_one(
        conn,
        """SELECT COUNT(*) AS n,min(happened_at) AS first FROM (
                    SELECT happened_at FROM attendance WHERE user_id=? AND status='absent'
                    UNION ALL SELECT happened_at FROM manual_marks
                    WHERE user_id=? AND status='absent'
                 ) WHERE happened_at>? AND happened_at<=?""",
        (uid, uid, now - cfg["absence_days"] * DAY, now),
    )
    if absences["n"]:
        future.append(absences["first"] + cfg["absence_days"] * DAY)
    raw = current
    current = clamp(cfg, current + proposed) if not temporary else current
    visible = clamp(cfg, current - active_points + (proposed if temporary else 0))
    name, access = tier(cfg, visible)
    saved = await fetch_one(conn, "SELECT venue_restricted FROM reputation WHERE user_id=?", (uid,))
    latched = access in ("approval", "closed") or (
        access == "warn" and saved is not None and saved["venue_restricted"]
    )
    if latched and access == "warn":
        access = "approval"
    # A finite pause contributes its duration. Overlapping sanctions are counted only once.
    anchor = max(last_reset, last_recovery)
    elapsed_since = anchor
    due = anchor + cfg["recovery_days"] * DAY
    paused = False
    for start, end in sorted(pauses, key=lambda p: p[0]):
        if start > now or (end is not None and end <= elapsed_since):
            continue
        start = max(start, elapsed_since)
        if start > due:
            break
        if end is None:
            paused = True
            break
        due += end - start
        elapsed_since = end
    eligible = bool(cfg["recovery_points"] and current < cfg["recovery_ceiling"])
    recovery_at = due if eligible and not paused else None
    if recovery_at is not None:
        future.append(recovery_at)
    state = Reputation(
        visible,
        absences["n"],
        max(blocks, default=None),
        min(future, default=None),
        name,
        access,
        recovery_at,
        bool(latched),
    )
    return state, cfg, raw


async def recover(conn, uid, now):
    state, cfg, raw = await snapshot(conn, uid, now)
    while state.recovery_at is not None and state.recovery_at <= now:
        at = state.recovery_at
        amount = min(cfg["recovery_points"], cfg["recovery_ceiling"] - raw)
        entry = await ledger_entry(
            conn,
            uid,
            None,
            {"key": "recovery", "name": "Восстановление", "delta": amount},
            "Период без нарушений",
            now,
            source=f"recovery:{at}",
            occurred=at,
        )
        if entry is None:
            break
        state, cfg, raw = await snapshot(conn, uid, now)
    return state


async def reprice_absences(conn, uid, actor, happened, now):
    # Later marks use the rule snapshot from their own date, never today's edited rates.
    rows = await conn.execute_fetchall(
        """SELECT * FROM reputation_actions WHERE user_id=?
        AND voided_at IS NULL AND absence_policy IS NOT NULL AND occurred_at>?
        ORDER BY occurred_at,id""",
        (uid, happened),
    )
    if not rows:
        return
    dates = [
        r[0]
        for r in await conn.execute_fetchall(
            """SELECT happened_at FROM attendance
        WHERE user_id=? AND status='absent' UNION ALL SELECT happened_at FROM manual_marks
        WHERE user_id=? AND status='absent' ORDER BY 1""",
            (uid, uid),
        )
    ]
    from bisect import bisect_right

    for row in rows:
        at = row["occurred_at"]
        days, rates = json.loads(row["absence_policy"])
        if at - happened >= days * DAY:
            continue
        count = bisect_right(dates, at) - bisect_right(dates, at - days * DAY)
        if not count:
            continue
        rule = rates[min(3, count) - 1]
        if rule["key"] == row["rule_key"] and rule["delta"] == row["delta"]:
            continue
        await conn.execute(
            """UPDATE reputation_actions SET voided_at=?,voided_by=?,
            void_reason='Пересчёт неявок' WHERE id=?""",
            (now, actor, row["id"]),
        )
        entry = await ledger_entry(
            conn,
            uid,
            actor,
            rule,
            "Пересчёт неявок",
            now,
            source=row["source_key"],
            event_id=row["event_id"],
            occurred=at,
            notify=False,
        )
        await conn.execute(
            "UPDATE reputation_actions SET absence_policy=? WHERE id=?",
            (row["absence_policy"], entry),
        )


async def mark_award(conn, uid, actor, source, status, old_status, happened, now, *, event_id=None):
    cfg, _ = await policy(conn)
    existing = await fetch_one(
        conn,
        """SELECT id,rule_key FROM reputation_actions WHERE user_id=?
                 AND source_key=? AND voided_at IS NULL""",
        (uid, source),
    )
    if old_status == status:
        return
    if existing:
        await conn.execute(
            "UPDATE reputation_actions SET voided_at=?,voided_by=?,void_reason=? WHERE id=?",
            (now, actor, "Исправление явки", existing["id"]),
        )
    if event_id is not None:
        await conn.execute(
            """UPDATE reputation_actions SET voided_at=?,voided_by=?,void_reason=?
               WHERE user_id=? AND source_key=? AND voided_at IS NULL""",
            (now, actor, "Явка подтверждена", uid, f"decline:{event_id}"),
        )
    trigger = status
    if status == "absent":
        # The current mark is present in the attendance source by the time this is called.
        count = await fetch_one(
            conn,
            """SELECT COUNT(*) AS n FROM (
                         SELECT happened_at FROM attendance WHERE user_id=? AND status='absent'
                         UNION ALL SELECT happened_at FROM manual_marks
                    WHERE user_id=? AND status='absent'
                     ) WHERE happened_at>? AND happened_at<=?""",
            (uid, uid, happened - cfg["absence_days"] * DAY, happened),
        )
        trigger = f"absent_{max(1, min(3, count['n']))}"
    rule = next(iter(await rules(conn, trigger)), None)
    if status == "excused":
        rule = {"key": "excused", "name": "Уважительная причина", "delta": 0}
    elif rule is None:
        rule = {"key": f"disabled:{trigger}", "name": "Автоматика отключена", "delta": 0}
    amount = rule["delta"]
    if status == "present":
        window = cfg["participation_days"] * DAY
        gains = await conn.execute_fetchall(
            """SELECT occurred_at,delta FROM reputation_actions WHERE user_id=? AND delta>0
               AND (source_key LIKE 'attendance:%' OR source_key LIKE 'manual:%')
               AND voided_at IS NULL AND occurred_at>? AND occurred_at<?""",
            (uid, happened - window, happened + window),
        )
        ends = {happened, *(r["occurred_at"] for r in gains if r["occurred_at"] >= happened)}
        used = max(
            sum(r["delta"] for r in gains if end - window < r["occurred_at"] <= end) for end in ends
        )
        amount = min(amount, max(0, cfg["participation_cap"] - used))
    # The migrated balance already contains the old +1/−1 mark. Correct that contribution once.
    historical = (
        old_status is not None
        and existing is None
        and not await fetch_one(
            conn,
            "SELECT 1 FROM reputation_actions WHERE user_id=? "
            "AND source_key=? AND rule_key IS NOT NULL",
            (uid, source),
        )
    )
    if historical:
        baseline_delta = {"present": 1, "absent": -1, "excused": 0}[old_status]
        await ledger_entry(
            conn,
            uid,
            actor,
            {"key": "legacy_adjust", "name": "Исправление старой явки", "delta": -baseline_delta},
            "Старая отметка учтена в начальном балансе",
            now,
            source=f"legacy:{source}",
            reset=False,
        )
    mark_id = await ledger_entry(
        conn,
        uid,
        actor,
        rule,
        "Отметка явки",
        now,
        source=source,
        event_id=event_id,
        occurred=happened,
        delta=amount,
        reset=amount < 0,
        notify=False,
    )

    if status == "absent":
        entries = await rules(conn)
        rates = [
            next(
                (r for r in entries if r["trigger"] == key),
                {"key": "disabled:" + key, "name": "Автоматика отключена", "delta": 0},
            )
            for key in ("absent_1", "absent_2", "absent_3")
        ]
        await conn.execute(
            "UPDATE reputation_actions SET absence_policy=? WHERE id=?",
            (json.dumps([cfg["absence_days"], rates]), mark_id),
        )
    if "absent" in (status, old_status):
        await reprice_absences(conn, uid, actor, happened, now)


async def admission_mode(conn, uid, event_id, now, cfg=None):
    if cfg is None:
        cfg, _ = await policy(conn)
    row = await fetch_one(
        conn,
        "SELECT score,blocked_until,next_check,venue_restricted FROM reputation WHERE user_id=?",
        (uid,),
    )
    if row and row["next_check"] is not None and row["next_check"] <= now:
        state, _, _ = await snapshot(conn, uid, now)
        score, restriction = state.score, state.blocked_until
        mode = state.access
    else:
        score, restriction = (row["score"], row["blocked_until"]) if row else (cfg["start"], None)
        _, mode = tier(cfg, clamp(cfg, score))
        if mode == "warn" and row and row["venue_restricted"]:
            mode = "approval"
    if restriction and restriction > now:
        return "sanction"
    if mode in ("approval", "closed") and cfg["manual_admission"] and event_id:
        if await fetch_one(
            conn, "SELECT 1 FROM event_admissions WHERE event_id=? AND user_id=?", (event_id, uid)
        ):
            return "open"
    return mode


async def event_access(db, uid, event_id, *, now=None):
    async with db.lock:
        return await admission_mode(
            db.conn, uid, event_id, int(time.time()) if now is None else now
        )


async def decline(conn, event_id, uid, starts, now, *, actor=0):
    cfg, _ = await policy(conn)
    if now >= starts:
        return
    late = starts - now < cfg["late_hours"] * 3600
    chosen = next(iter(await rules(conn, "late" if late else "timely")), None)
    source = f"decline:{event_id}"
    existing = await fetch_one(
        conn,
        "SELECT * FROM reputation_actions WHERE user_id=? AND source_key=? AND voided_at IS NULL",
        (uid, source),
    )
    if existing:
        if existing["delta"] != 0 or chosen is None or chosen["delta"] == 0:
            return
        await conn.execute(
            "UPDATE reputation_actions SET voided_at=?,void_reason=? WHERE id=?",
            (now, "Повторный отказ ближе к началу", existing["id"]),
        )
    await ledger_entry(
        conn,
        uid,
        actor,
        chosen,
        "Отказ от записи на событие",
        now,
        source=source,
        event_id=event_id,
    )
    from .attendance import recompute

    await recompute(conn, uid, now)


async def set_admission(db, event_id, uid, actor, allowed):
    from .domain import require_event

    async with db.transaction() as conn:
        event = await require_event(conn, event_id)
        if event["side"] != "MEM" or event["state"] in ("done", "canceled"):
            raise UserError("Допуск можно менять для открытого события MEM.")
        if allowed:
            cfg, _ = await policy(conn)
            if not cfg["manual_admission"]:
                raise UserError("Ручной допуск отключён в настройках репутации.")
            await conn.execute(
                "INSERT OR REPLACE INTO event_admissions VALUES(?,?,?,unixepoch())",
                (event_id, uid, actor),
            )
        else:
            await conn.execute(
                "DELETE FROM event_admissions WHERE event_id=? AND user_id=?", (event_id, uid)
            )
        await record_change(
            conn,
            actor,
            "reputation",
            "reputation.admission",
            "event",
            event_id,
            {"user": uid, "allowed": allowed},
        )


async def apply_rule_in(
    conn, users, actor, key, trigger, reason, now, *, event_id=None, source=None
):
    from .attendance import recompute
    from .domain import require_event

    rule = next((r for r in await rules(conn, trigger) if r["key"] == key), None)
    if not rule:
        raise UserError("Правило отключено или изменилось. Открой список заново.")
    if trigger == "distinction":
        event = await require_event(conn, event_id)
        if event["side"] != "MEM" or event["state"] != "done":
            raise UserError("Награда за участие доступна для завершённого события MEM.")
        for uid in users:
            if not await fetch_one(
                conn,
                "SELECT 1 FROM attendance WHERE event_id=? AND user_id=? AND status='present'",
                (event_id, uid),
            ):
                raise UserError("Награждать здесь можно только участников с подтверждённой явкой.")
    count = 0
    for uid in sorted(set(users)):
        identity = f"distinction:{event_id}" if trigger == "distinction" else source
        if await ledger_entry(
            conn,
            uid,
            actor,
            rule,
            reason,
            now,
            source=identity,
            event_id=event_id,
        ):
            await recompute(conn, uid, now)
            count += 1
    return count


async def void_entry(db, uid, entry_id, actor, reason, *, notify=False):
    from .attendance import recompute

    now = int(time.time())
    reason = clean_entry(reason, 240, "Причина отмены")
    async with db.transaction() as conn:
        row = await fetch_one(
            conn, "SELECT * FROM reputation_actions WHERE id=? AND user_id=?", (entry_id, uid)
        )
        if not row or not row["rule_key"] or row["voided_at"] is not None:
            raise UserError("Начисление уже отменено или относится к старой истории.")
        key = row["source_key"] or ""
        if key.startswith(("case:", "case-points:", "recovery:")):
            raise UserError(
                "Аннулируй нарушение в карточке. Восстановление можно скорректировать вручную."
            )
        await conn.execute(
            "UPDATE reputation_actions SET voided_at=?,voided_by=?,void_reason=? WHERE id=?",
            (now, actor, reason, entry_id),
        )
        await record_change(
            conn,
            actor,
            "reputation",
            "reputation.void",
            "member",
            uid,
            {"entry": entry_id, "delta": row["delta"], "reason": reason},
        )
        if key.startswith("attendance:"):
            await conn.execute(
                "DELETE FROM attendance WHERE user_id=? AND event_id=? AND status='absent'",
                (uid, row["event_id"]),
            )
        elif key.startswith("manual:"):
            _, day, name = key.split(":", 2)
            await conn.execute(
                "DELETE FROM manual_marks WHERE user_id=? AND day=? AND "
                "reason_key=? AND status='absent'",
                (uid, day, name),
            )
        if key.startswith(("attendance:", "manual:")):
            await reprice_absences(conn, uid, actor, row["occurred_at"], now)
        await recompute(conn, uid, now, notify_status=False)
        if notify:
            await enqueue(
                conn,
                f"void:{entry_id}",
                "reputation_dm",
                0,
                uid,
                reason=f"Отменено · {row['rule_name']} · {reason}",
            )


async def deliver(bot, guild, job, data):
    import discord

    from .access import staff_channel, verified_member
    from .attendance import reputation_text
    from .bot_feedback import dm_text

    row = None
    if job["kind"] in ("reputation_log", "reputation_manual_dm"):
        row = await bot.db.one(
            "SELECT * FROM reputation_actions WHERE id=? AND user_id=?",
            (job["subject_id"], job["user_id"]),
        )
        if not row:
            return "skipped"
    if job["kind"] == "reputation_log":
        cfg = await bot.db.one("SELECT moderation_channel FROM instance WHERE id=1")
        ch = guild.get_channel(data["channel"])
        if cfg["moderation_channel"] != data["channel"] or not staff_channel(guild, ch):
            return "skipped"
        author = f"<@{row['actor_id']}>" if row["actor_id"] else "Система"
        description = (
            f"<@{row['user_id']}> · {row['delta']:+d} · {row['rule_name']}\n"
            f"Автор · {author} · <t:{row['created']}:f>\n"
            f"{discord.utils.escape_markdown(row['reason'])}"
        )
        await ch.send(description, allowed_mentions=discord.AllowedMentions.none())
        return "sent"
    member = await verified_member(guild, job["user_id"])
    if not member:
        return "skipped"
    state = await bot.roles.attendance.reputation(member.id)
    if row:
        from .moderation import member_can_manage

        actor = await verified_member(guild, data["actor"])
        if row["voided_at"] or not await member_can_manage(bot, guild, actor):
            return "skipped"
        text = f"Корректировка {row['delta']:+d} · {row['reason']}"
    else:
        text = "Обновление репутации на сервере."
        items = await bot.db.rows(
            """SELECT rule_name,delta FROM reputation_actions
               WHERE user_id=? AND rule_key IS NOT NULL AND rule_key NOT IN
                   ('balance','legacy_adjust','recovery')
               AND (source_key IS NULL OR source_key NOT LIKE 'case:%'
                    AND source_key NOT LIKE 'case-points:%')
               AND voided_at IS NULL AND created>=? AND created<? AND delta!=0
               ORDER BY id DESC LIMIT 5""",
            (member.id, data["since"], data.get("until", int(time.time()) + 1)),
        )
        if items:
            text += "\n" + "\n".join(f"{r['rule_name']} · {r['delta']:+d}" for r in items)
    try:
        await member.send(
            dm_text(text + "\n" + reputation_text(state)),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.Forbidden:
        return "closed_dm"
    return "sent"
