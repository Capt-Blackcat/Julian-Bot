import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime

from .community_db import enqueue
from .domain import (
    UserError,
    clean_entry,
    fetch_one,
    group_key,
    parse_time,
    record_change,
    require_event,
)
from .reputation import (
    ACCESS,
    DEFAULT,
    admission_mode,
    clamp,
    ledger_entry,
    mark_award,
    policy,
    queue_digest,
    recover,
    snapshot,
    tier,
)

DAY = 86_400
WINDOW = 30 * DAY
ATTENDANCE_LABELS = {"present": "Явка", "absent": "Неявка", "excused": "Уважительная причина"}


@dataclass(frozen=True)
class Reputation:
    score: int
    strikes: int
    blocked_until: int | None
    next_check: int | None


def calculate_reputation(history, now, *, reset=None, first=14, extra=7, maximum=90):
    """Review past changes in event order so corrections preserve causality."""
    balance = 0
    strikes = deque()
    restriction = reset["manual_until"] if reset else None
    reset_at = reset["created"] if reset else -1
    streak = 0
    for mark in history:
        at, status = mark["happened_at"], mark["status"]
        balance += (status == "present") - (status == "absent")
        if at <= reset_at:
            continue
        while strikes and strikes[0] <= at - WINDOW:
            strikes.popleft()
        if status == "present":
            streak += 1
            if strikes:
                strikes.popleft()
            if restriction and restriction > at:
                restriction = max(at, restriction - min(streak, 3) * DAY)
        if status == "absent":
            streak = 0
            strikes.append(at)
            if len(strikes) >= 3:
                restriction = (
                    restriction + extra * DAY
                    if restriction and restriction > at
                    else at + (first + extra * (len(strikes) - 3)) * DAY
                )
                restriction = min(restriction, at + maximum * DAY)
    while strikes and strikes[0] <= now - WINDOW:
        strikes.popleft()
    if restriction and restriction <= now:
        restriction = None
    upcoming = [restriction] if restriction else []
    if strikes:
        upcoming.append(strikes[0] + WINDOW)
    return Reputation(balance, len(strikes), restriction, min(upcoming, default=None))


async def replay(conn, user_id, now):
    state, _, _ = await snapshot(conn, user_id, now)
    return state


async def recompute(conn, user_id, now, *, notify_status=True):
    previous = await fetch_one(
        conn, "SELECT score,blocked_until FROM reputation WHERE user_id=?", (user_id,)
    )
    state = await recover(conn, user_id, now)
    cfg, _ = await policy(conn)
    old_score = clamp(cfg, previous["score"]) if previous else cfg["start"]
    if (
        notify_status
        and cfg["notify_status"]
        and (
            tier(cfg, old_score)[0] != state.name
            or (previous["blocked_until"] if previous else None) != state.blocked_until
        )
    ):
        await queue_digest(conn, user_id, now, cfg)
    await conn.execute(
        "INSERT INTO reputation(user_id,score,strikes,blocked_until,next_check,venue_restricted) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET score=excluded.score,"
        "strikes=excluded.strikes,blocked_until=excluded.blocked_until,"
        "next_check=excluded.next_check,venue_restricted=excluded.venue_restricted",
        (
            user_id,
            state.score,
            state.strikes,
            state.blocked_until,
            state.next_check,
            state.venue_restricted,
        ),
    )
    return state


def reputation_name(row):
    return row.get("name") or tier(DEFAULT, max(0, min(100, row["score"])))[0]


def reputation_text(row):
    end = row["blocked_until"]
    mode = row.get("access")
    restriction = f"\nОграничение до <t:{end}:f>." if end else ""
    recovery = row.get("recovery_at")
    return (
        f"{reputation_name(row)} · баланс {row['score']} · неявок {row['strikes']}"
        + (f"\nДоступ к событиям · {ACCESS[mode]}" if mode else "")
        + restriction
        + (f"\nВосстановление <t:{recovery}:R>." if recovery else "")
    )


async def freeze_roster(conn, event_id, native_id, now, *, candidates=None):
    cur = await conn.execute(
        "INSERT OR IGNORE INTO event_closures(event_id,frozen_at) VALUES(?,?)",
        (event_id, now),
    )
    if cur.rowcount == 0:
        return
    if candidates is None:
        candidates = [
            r["user_id"]
            for r in await conn.execute_fetchall(
                "SELECT user_id FROM interests WHERE event_id=? UNION SELECT "
                "user_id FROM live_roster WHERE native_id=?",
                (native_id, native_id),
            )
        ]
    await conn.execute("DELETE FROM live_roster WHERE native_id=?", (native_id,))
    cfg, _ = await policy(conn)
    eligible = [
        uid
        for uid in sorted(set(candidates))
        if await admission_mode(conn, uid, event_id, now, cfg) in ("open", "warn")
    ]
    await conn.executemany(
        "INSERT INTO roster(event_id,user_id) VALUES(?,?)",
        [(event_id, uid) for uid in eligible],
    )


async def ask_attendance(conn, event_id):
    await enqueue(conn, f"roll-call:{event_id}", "roll_call", event_id)


async def hold_canceled_subscriptions(conn, native_id, event_id, now):
    cfg, _ = await policy(conn)
    rows = await conn.execute_fetchall(
        "SELECT user_id FROM interests WHERE event_id=?", (native_id,)
    )
    holders = [
        (native_id, row["user_id"], now + 3 * 3600)
        for row in rows
        if await admission_mode(conn, row["user_id"], event_id, now, cfg) in ("open", "warn")
    ]
    await conn.executemany("INSERT OR IGNORE INTO canceled_role_holds VALUES(?,?,?)", holders)


async def mark_finished(conn, event_id, now, *, ask, feedback):
    cfg, _ = await policy(conn)
    cur = await conn.execute(
        "UPDATE event_closures SET closed_at=?,hold_until=? WHERE event_id=? AND closed_at IS NULL",
        (now, now + cfg["hold_hours"] * 3600, event_id),
    )
    if cur.rowcount:
        if ask:
            await ask_attendance(conn, event_id)
        if feedback:
            await enqueue(conn, f"review-setup:{event_id}", "review_setup", event_id)


async def change_mark(
    conn, event_id, user_id, status, actor, reason, happened, now, *, additional=False, notify=True
):
    old = await fetch_one(
        conn,
        "SELECT status,reason FROM attendance WHERE event_id=? AND user_id=?",
        (event_id, user_id),
    )
    if old == {"status": status, "reason": reason}:
        return
    await conn.execute(
        "INSERT INTO attendance(event_id,user_id,status,happened_at,actor_id,reason,additional) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id,user_id) DO UPDATE SET "
        "status=excluded.status,actor_id=excluded.actor_id,reason=excluded.reason",
        (event_id, user_id, status, happened, actor, reason, int(additional)),
    )
    cur = await conn.execute(
        "INSERT INTO reputation_actions(user_id,actor_id,event_id,action,reason,created) "
        "VALUES(?,?,?,?,?,?)",
        (user_id, actor, event_id, status, reason, now),
    )
    await record_change(
        conn,
        actor,
        "reputation",
        "attendance.mark",
        "member",
        user_id,
        {"event_id": event_id, "before": old, "status": status, "reason": reason},
    )
    await mark_award(
        conn,
        user_id,
        actor,
        f"attendance:{event_id}",
        status,
        old["status"] if old else None,
        happened,
        now,
        event_id=event_id,
    )
    state = await recompute(conn, user_id, now, notify_status=notify)
    if notify:
        await enqueue(
            conn,
            f"attendance:{cur.lastrowid}",
            "attendance_dm",
            event_id,
            user_id,
            mark=status,
            correction=old is not None,
            strikes=state.strikes,
            blocked_until=state.blocked_until,
            score=state.score,
            name=state.name,
            access=state.access,
        )


class Attendance:
    def __init__(self, db):
        self.db = db

    async def reputation(self, user_id, *, now=None):
        now = int(time.time()) if now is None else now
        async with self.db.lock:
            result = asdict(await replay(self.db.conn, user_id, now))
            row = await fetch_one(
                self.db.conn, "SELECT applied_role FROM reputation WHERE user_id=?", (user_id,)
            )
            if row:
                result["applied_role"] = row["applied_role"]
            return result

    async def debug_roll_call(self, request_id, actor, roster, absent, excused):
        roster, absent, excused = set(roster), set(absent), set(excused)
        if not 1 <= len(roster) <= 25 or not (absent | excused) <= roster or absent & excused:
            raise UserError("Проверь список участников и отметки.")
        now = int(time.time())
        async with self.db.transaction() as conn:
            if await fetch_one(
                conn,
                "SELECT 1 FROM jobs WHERE kind='debug_attendance' AND subject_id=?",
                (request_id,),
            ):
                raise UserError("Тест уже запущен.")
            template = await fetch_one(conn, "SELECT review_criteria FROM instance WHERE id=1", ())
            config = (
                await fetch_one(
                    conn, "SELECT anonymous,comment_required FROM feedback_template WHERE id=1", ()
                )
                or {}
            )
            for uid in sorted(roster):
                mark = "absent" if uid in absent else "excused" if uid in excused else "present"
                await enqueue(
                    conn,
                    f"debug-attendance:{request_id}:{uid}",
                    "debug_attendance",
                    request_id,
                    uid,
                    actor=actor,
                    mark=mark,
                    expires=now + 3600,
                    criteria=template["review_criteria"],
                    config=config,
                )
            await record_change(
                conn,
                actor,
                "attendance",
                "attendance.debug",
                "debug",
                request_id,
                {"recipients": len(roster), "present": len(roster - absent - excused)},
            )
        return len(roster - absent - excused)

    async def roster(self, event_id):
        rows = await self.db.rows(
            "SELECT user_id FROM roster WHERE event_id=? ORDER BY user_id", (event_id,)
        )
        return {row["user_id"] for row in rows}

    async def close(
        self,
        event_id,
        native_id,
        actor,
        candidates,
        absent,
        additional=(),
        *,
        excused=(),
        bonuses=None,
        now=None,
    ):
        now = int(time.time()) if now is None else now
        absent, candidates, excused = set(absent), set(candidates), set(excused)
        if not excused <= candidates or excused & absent:
            raise UserError("Уважительная отметка нужна только записавшемуся вне списка неявок.")
        if not absent <= candidates:
            raise UserError("В списке отсутствующих есть участник вне списка записи.")
        async with self.db.transaction() as conn:
            event = await require_event(conn, event_id)
            if event["state"] != "done":
                raise UserError("Сначала заверши событие.")
            await freeze_roster(conn, event_id, native_id, now, candidates=candidates)
            stored = set(
                row["user_id"]
                for row in await conn.execute_fetchall(
                    "SELECT user_id FROM roster WHERE event_id=?", (event_id,)
                )
            )
            if stored != candidates:
                raise UserError("Список записи изменился. Открой сверку заново.")
            closed = await fetch_one(
                conn, "SELECT * FROM event_closures WHERE event_id=?", (event_id,)
            )
            if closed["recorded_at"] is not None:
                raise UserError("Явка уже записана. Правки доступны в «Списке плохих детей».")
            present = (stored - absent - excused) | (set(additional) - stored)
            await mark_finished(conn, event_id, now, ask=False, feedback=bool(native_id or present))
            happened = closed["closed_at"] if closed["closed_at"] is not None else now
            for user_id in sorted(present | absent | excused):
                await change_mark(
                    conn,
                    event_id,
                    user_id,
                    "excused"
                    if user_id in excused
                    else "absent"
                    if user_id in absent
                    else "present",
                    actor,
                    "",
                    happened,
                    now,
                    additional=user_id in present - stored,
                )
            if bonuses:
                from .reputation import apply_rule_in

                grouped = {}
                for uid, (key, reason) in bonuses.items():
                    if uid in present:
                        grouped.setdefault((key, reason), []).append(uid)
                for (key, reason), users in grouped.items():
                    await apply_rule_in(
                        conn, users, actor, key, "distinction", reason, now, event_id=event_id
                    )
            await conn.execute(
                "UPDATE event_closures SET recorded_at=?,recorded_by=? WHERE event_id=?",
                (now, actor, event_id),
            )
            if present and not closed["feedback_thread"]:
                await enqueue(conn, f"review-setup:{event_id}", "review_setup", event_id)
                await conn.execute(
                    "UPDATE jobs SET status='queued',retry_at=0,attempts=0 WHERE key=? "
                    "AND status IN ('queued','blocked','skipped')",
                    (f"review-setup:{event_id}",),
                )
            if closed["feedback_thread"]:
                for user_id in sorted(present):
                    await enqueue(
                        conn, f"review-dm:{event_id}:{user_id}", "review_dm", event_id, user_id
                    )
        return len(present), len(absent)

    async def correct(self, event_id, user_id, actor, status, reason, *, now=None, notify=True):
        if status not in ATTENDANCE_LABELS:
            raise UserError("Неизвестная отметка явки.")
        reason = clean_entry(reason, 240, "Причина")
        now = int(time.time()) if now is None else now
        async with self.db.transaction() as conn:
            closed = await fetch_one(
                conn, "SELECT * FROM event_closures WHERE event_id=?", (event_id,)
            )
            if not closed or closed["recorded_at"] is None:
                raise UserError(
                    "Сначала запиши явку через /с событие завершить. "
                    "Если встречи нет в Julian, оставь поле «событие» пустым."
                )
            row = await fetch_one(
                conn,
                "SELECT additional FROM attendance WHERE event_id=? AND user_id=?",
                (event_id, user_id),
            )
            if not row:
                await require_event(conn, event_id)
            await change_mark(
                conn,
                event_id,
                user_id,
                status,
                actor,
                reason,
                closed["closed_at"],
                now,
                additional=not row or bool(row["additional"]),
                notify=notify,
            )

            if notify and status == "present" and closed["feedback_thread"]:
                await enqueue(
                    conn, f"review-dm:{event_id}:{user_id}", "review_dm", event_id, user_id
                )

    async def late_mark(self, uid, actor, event_id, day, reason, tz, *, notify=False):
        from .reputation import rules

        now = int(time.time())
        reason = clean_entry(reason, 240, "Причина")
        async with self.db.transaction() as conn:
            if event_id:
                event = await fetch_one(
                    conn,
                    "SELECT starts FROM events WHERE id=? AND archived=0 AND "
                    "state!='canceled' AND EXISTS (SELECT 1 FROM event_groups m JOIN "
                    "groups g ON g.id=m.group_id WHERE m.event_id=events.id AND "
                    "g.side='MEM')",
                    (event_id,),
                )
                if not event or not event["starts"]:
                    raise UserError("Выбери прошедшее событие MEM.")
                happened = event["starts"]
                if await fetch_one(
                    conn, "SELECT 1 FROM attendance WHERE event_id=? AND user_id=?", (event_id, uid)
                ):
                    raise UserError("Сначала исправь существующую отметку явки.")
                source = f"decline:{event_id}"
            else:
                today = datetime.fromtimestamp(now, tz).date().isoformat()
                day = day or today
                try:
                    if datetime.strptime(day, "%Y-%m-%d").date().isoformat() != day:
                        raise ValueError
                except ValueError:
                    raise UserError("Дата нужна в формате ГГГГ-ММ-ДД.") from None
                happened = now if day == today else parse_time(day, tz, end_of_day=True) - 1
                source = f"late:{day}:{group_key(reason)}"
                if await fetch_one(
                    conn,
                    "SELECT 1 FROM manual_marks WHERE user_id=? AND day=? AND reason_key=?",
                    (uid, day, group_key(reason)),
                ):
                    raise UserError("Уже есть отметка явки за эту встречу.")
            if happened > now:
                raise UserError("Выбери прошедшую дату.")
            rule = next(iter(await rules(conn, "late")), None)
            if not rule:
                raise UserError("Правило позднего отказа отключено.")
            entry = await ledger_entry(
                conn,
                uid,
                actor,
                rule,
                reason,
                now,
                source=source,
                event_id=event_id,
                occurred=happened,
                notify=False,
            )
            if not entry:
                raise UserError("За эту встречу отказ уже записан.")
            await recompute(conn, uid, now, notify_status=False)
            if notify:
                await enqueue(
                    conn, f"late:{entry}", "reputation_manual_dm", entry, uid, actor=actor
                )

    async def manual_mark(
        self, user_id, actor, status, reason, request_id, tz, day=None, *, now=None, notify=True
    ):
        """One external meeting per participant, local date and normalized meeting name."""
        if status not in ATTENDANCE_LABELS:
            raise UserError("Неизвестная отметка явки.")
        reason = clean_entry(reason, 240, "Причина")
        now = int(time.time()) if now is None else now
        today = datetime.fromtimestamp(now, tz).date().isoformat()
        day = day.strip() if day is not None else today
        try:
            if len(day) != 10 or datetime.strptime(day, "%Y-%m-%d").date().isoformat() != day:
                raise ValueError
        except ValueError:
            raise UserError("Введи дату встречи в формате 2026-12-07.") from None
        if day > today:
            raise UserError("Дата явки не может быть в будущем.")
        happened = now if day == today else parse_time(day, tz, end_of_day=True) - 1
        key = (user_id, day, group_key(reason))
        async with self.db.transaction() as conn:
            old = await fetch_one(
                conn,
                "SELECT id,status,happened_at FROM manual_marks WHERE user_id=? AND day=? "
                "AND reason_key=?",
                key,
            )
            if await fetch_one(
                conn, "SELECT 1 FROM reputation_actions WHERE request_id=?", (request_id,)
            ):
                raise UserError("Эта правка уже обработана.")
            await conn.execute(
                "UPDATE reputation_actions SET "
                "voided_at=?,voided_by=?,void_reason='Исправление явки' WHERE "
                "user_id=? AND source_key=? AND voided_at IS NULL",
                (now, actor, user_id, f"late:{day}:{key[2]}"),
            )
            if old and old["status"] == status:
                raise UserError("Такая отметка за эту встречу уже есть.")
            await conn.execute(
                "INSERT INTO manual_marks(user_id,day,reason_key,reason,status,happened_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,day,reason_key) DO UPDATE SET "
                "status=excluded.status",
                (*key, reason, status, happened),
            )
            await conn.execute(
                "INSERT INTO reputation_actions(user_id,actor_id,action,reason,created,request_id) "
                "VALUES(?,?,?,?,?,?)",
                (user_id, actor, status, reason, now, request_id),
            )
            await record_change(
                conn,
                actor,
                "reputation",
                "attendance.manual",
                "member",
                user_id,
                {"day": day, "before": old, "status": status, "reason": reason},
            )
            await mark_award(
                conn,
                user_id,
                actor,
                f"manual:{day}:{key[2]}",
                status,
                old["status"] if old else None,
                happened,
                now,
            )
            state = await recompute(conn, user_id, now, notify_status=notify)
            if notify:
                await enqueue(
                    conn,
                    f"manual-mark:{request_id}",
                    "reputation_dm",
                    0,
                    user_id,
                    mark=status,
                    day=day,
                    reason=reason,
                )
        return state

    async def adjust_balance(
        self, user_id, actor, delta, reason, request_id, *, expected=None, notify=False
    ):
        if type(delta) is not int or not 1 <= abs(delta) <= 9999:
            raise UserError("Укажи изменение от −9999 до +9999, кроме нуля.")
        reason = clean_entry(reason, 240, "Причина")
        now = int(time.time())
        async with self.db.transaction() as conn:
            if expected is not None and await replay(conn, user_id, now) != expected:
                raise UserError("Репутация изменилась. Открой новый предпросмотр.")
            entry = await ledger_entry(
                conn,
                user_id,
                actor,
                {"key": "balance", "name": "Ручная корректировка", "delta": delta},
                reason,
                now,
                request_id=request_id,
            )
            if entry is None:
                raise UserError("Эта корректировка уже применена.")
            state = await recompute(conn, user_id, now, notify_status=False)
            if notify:
                await enqueue(
                    conn, f"rep-manual:{entry}", "reputation_manual_dm", entry, user_id, actor=actor
                )
        return state

    async def reset(self, user_id, actor, days, reason, *, now=None, notify=False):
        if not 0 <= days <= 90:
            raise UserError("Укажи от 0 до 90 дней. Ноль снимает ограничение.")
        reason = clean_entry(reason, 240, "Причина")
        now = int(time.time()) if now is None else now
        async with self.db.transaction() as conn:
            await conn.execute(
                "INSERT INTO reputation_actions"
                "(user_id,actor_id,action,reason,created,manual_until,source_key) "
                "VALUES(?,?,'reset',?,?,?,'live-reset')",
                (user_id, actor, reason, now, now + days * DAY if days else None),
            )
            await record_change(
                conn,
                actor,
                "reputation",
                "reputation.reset",
                "member",
                user_id,
                {"reason": reason, "days": days},
            )
            state = await recompute(conn, user_id, now, notify_status=False)
            if notify:
                await enqueue(
                    conn,
                    f"restriction:{user_id}:{now}:{actor}",
                    "reputation_dm",
                    0,
                    user_id,
                    reason=reason,
                )
        return state

    async def refresh_expired(self, now):
        async with self.db.transaction() as conn:
            due = await conn.execute_fetchall(
                "SELECT user_id,blocked_until FROM reputation WHERE next_check<=?", (now,)
            )
            for row in due:
                await recompute(conn, row["user_id"], now)
            holds = await conn.execute(
                "UPDATE event_closures SET hold_until=NULL WHERE hold_until<=?", (now,)
            )
            canceled = await conn.execute("DELETE FROM canceled_role_holds WHERE until<=?", (now,))
        return bool(due or holds.rowcount or canceled.rowcount)

    async def interested_notice(self, native_id, user_id, granted):
        now = int(time.time())
        row = await self.reputation(user_id, now=now)
        # A fresh click after an unsubscribe can notify, with a per-hour anti-spam window.
        category = "blocked" if row["blocked_until"] else "interest"
        subject = 0 if category == "blocked" else native_id
        async with self.db.transaction() as conn:
            await enqueue(
                conn,
                f"{category}:{subject}:{user_id}:{now // 3600}",
                "interest_dm",
                native_id,
                user_id,
                granted=granted,
                blocked_until=row["blocked_until"],
                strikes=row["strikes"],
                score=row["score"],
            )
