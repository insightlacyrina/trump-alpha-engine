from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

LOGGER = logging.getLogger(__name__)


def backup_databases(root: Path, paths: tuple[Path, ...], now: datetime, keep_days: int = 14) -> None:
    destination = root / "backups"
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    today = now.date().isoformat()
    with TemporaryDirectory(dir=destination, prefix=".partial-") as temporary:
        for path in paths:
            with closing(sqlite3.connect(path)) as source, closing(
                sqlite3.connect(Path(temporary) / path.name)
            ) as target:
                source.backup(target)
                if target.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise sqlite3.DatabaseError("Portfolio backup failed integrity check")
        backup = destination / today
        if not backup.exists():
            backup.mkdir(mode=0o700)
        for file in Path(temporary).iterdir():
            os.replace(file, backup / file.name)
    cutoff = (now - timedelta(days=keep_days)).date().isoformat()
    for directory in destination.iterdir():
        if directory.is_dir() and directory.name[0].isdigit() and directory.name < cutoff:
            for path in paths:
                (directory / path.name).unlink(missing_ok=True)
            if not any(directory.iterdir()):
                directory.rmdir()


async def periodic(fn, interval: float, health: dict[str, str], name: str) -> None:
    delay = interval
    while True:
        try:
            await fn()
        except Exception as exc:  # noqa: BLE001
            old = health.get(name)
            health[name] = type(exc).__name__
            if old != health[name]:
                LOGGER.warning("Portfolio %s deferred (%s)", name, health[name])
            delay = max(interval, min(60, max(1, delay) * 2))
        else:
            health.pop(name, None)
            delay = interval
        await asyncio.sleep(delay)
