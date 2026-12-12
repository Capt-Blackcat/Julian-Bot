import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from .timezones import timezone


@dataclass(frozen=True)
class Config:
    token: str
    guild_id: int
    event_role_id: int
    organizer_role_id: int
    timezone: ZoneInfo
    database_path: Path
    reconcile_seconds: int = 600
    voice_channel_id: int | None = None
    setup_role_id: int | None = None
    modmail_enabled: bool = False
    curator_user_id: int | None = None

    @classmethod
    def from_env(cls):
        load_dotenv()
        token = os.getenv("DISCORD_TOKEN", "")
        if not token or token == "put_bot_token_here":
            raise ValueError("Заполни DISCORD_TOKEN в .env")
        ids = {}
        for key in ("GUILD_ID", "EVENT_ROLE_ID", "ORGANIZER_ROLE_ID"):
            value = os.getenv(key, "")
            if key != "GUILD_ID" and (not value or value.isdecimal() and int(value) == 0):
                ids[key] = 0
                continue
            if not value.isdecimal() or int(value) <= 0:
                raise ValueError(f"Заполни {key}: положительный Discord ID")
            ids[key] = int(value)
        if ids["EVENT_ROLE_ID"] and ids["EVENT_ROLE_ID"] == ids["ORGANIZER_ROLE_ID"]:
            raise ValueError("Роль участников и роль организаторов должны различаться")
        seconds = int(os.getenv("RECONCILE_SECONDS", "600"))
        if seconds < 60:
            raise ValueError("RECONCILE_SECONDS должен быть не меньше 60")
        return cls(
            token,
            ids["GUILD_ID"],
            ids["EVENT_ROLE_ID"],
            ids["ORGANIZER_ROLE_ID"],
            timezone(os.getenv("TIMEZONE", "UTC")),
            Path(os.getenv("DATABASE_PATH", "data/julian-iii.sqlite3")),
            seconds,
            modmail_enabled=os.getenv("MODMAIL_ENABLED", "0") == "1",
        )
