"""One gateway consumer per Discord application and guild for the local service account."""

import os
import sqlite3
import tempfile
from pathlib import Path


def acquire_instance(application_id, guild_id, directory=None):
    if directory is None:
        account = os.getuid() if hasattr(os, "getuid") else "local"
        directory = Path(tempfile.gettempdir()) / f"julian-runtime-{account}"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or hasattr(os, "getuid") and directory.stat().st_uid != os.getuid():
        raise RuntimeError("Каталог блокировки Julian должен принадлежать пользователю службы.")
    # SQLite's OS lock works on both Windows and Linux and is released on process exit.
    lock = sqlite3.connect(directory / f"{application_id}-{guild_id}.lock", timeout=0)
    try:
        lock.execute("BEGIN EXCLUSIVE")
    except sqlite3.Error as exc:
        lock.close()
        if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise RuntimeError(
                "Julian уже запущен для этого бота и сервера. "
                "Завершите предыдущую копию перед запуском этой."
            ) from exc
        raise
    return lock
