"""Common timezone names accepted alongside canonical IANA identifiers."""

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

EXAMPLES = "Europe/Moscow, Москва, MSK, Berlin, Amsterdam, Yerevan, New York"
ALIASES = {
    "Europe/Moscow": ("Moscow", "Москва", "MSK"),
    "Europe/Berlin": ("Berlin", "Берлин"),
    "Europe/Amsterdam": ("Amsterdam", "Амстердам"),
    "Asia/Yerevan": ("Yerevan", "Ереван", "AMT"),
    "America/New_York": ("New York", "Нью-Йорк", "NYC"),
    "UTC": ("GMT", "УТЦ"),
}


def key(value):
    return re.sub(r"[\s_\-]+", " ", value.strip().casefold())


ZONES = {key(name): zone for zone, names in ALIASES.items() for name in (zone, *names)}


def timezone(value):
    try:
        return ZoneInfo(ZONES.get(key(value), value.strip()))
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError(f"Часовой пояс не найден. Примеры: {EXAMPLES}.") from exc
