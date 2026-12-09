"""Flexible event intervals stored as distinct minutes before the due time."""

import re

UNITS = {"мин": 1, "ч": 60, "д": 1440, "нед": 10080}
ALIASES = {
    "мин": ("мин", "м", "минута", "минуту", "минуты", "минут", "m"),
    "ч": ("ч", "час", "часа", "часов", "h"),
    "д": ("д", "день", "дня", "дней", "d"),
    "нед": ("нед", "н", "неделя", "неделю", "недели", "недель", "w"),
}
MULTIPLIERS = {alias: UNITS[unit] for unit, names in ALIASES.items() for alias in names}
EXAMPLE = "20 мин, 2 дня, 1 нед"
MAX_OFFSET = 365 * UNITS["д"]
MAX_INTERVALS = 12


def normalize_offsets(offsets):
    values = sorted(set(offsets))
    if (
        not values
        or len(values) > MAX_INTERVALS
        or any(type(value) is not int or not 0 <= value <= MAX_OFFSET for value in values)
    ):
        raise ValueError(f"Укажи до {MAX_INTERVALS} интервалов от 0 минут до 365 дней.")
    return values


def parse_offsets(text, default_unit="мин"):
    if not text.strip():
        return None
    offsets = []
    for part in re.split(r"[,;\n]+", text.strip().lower()):
        match = re.fullmatch(r"\s*([0-9]{1,6})\s*([a-zа-я]*)\.?\s*", part)
        unit = (match[2] or default_unit) if match else None
        if unit not in MULTIPLIERS:
            raise ValueError(f"Числа без подписи означают минуты. Пример: {EXAMPLE}.")
        offsets.append(int(match[1]) * MULTIPLIERS[unit])
    return normalize_offsets(offsets)


def format_offset(minutes):
    if minutes == 0:
        return "в момент начала"
    for unit, forms in (
        ("нед", ("неделю", "недели", "недель")),
        ("д", ("день", "дня", "дней")),
        ("ч", ("час", "часа", "часов")),
        ("мин", ("минуту", "минуты", "минут")),
    ):
        count, rest = divmod(minutes, UNITS[unit])
        if not rest:
            form = 0 if count % 10 == 1 and count % 100 != 11 else 2
            if form == 2 and 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
                form = 1
            return f"{count} {forms[form]}"


def format_offsets(offsets):
    return ", ".join(format_offset(minutes) for minutes in sorted(set(offsets), reverse=True))


def reminder_timing(offsets):
    advance = [minute for minute in offsets if minute > 0]
    parts = ["за " + format_offsets(advance)] if advance else []
    if 0 in offsets:
        parts.append("в момент начала")
    return " и ".join(parts)
