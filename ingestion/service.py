from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import httpx

from common.models import RawEvent

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Batch:
    events: list[RawEvent]
    cursor: str | None


class SourcePlugin(Protocol):
    name: str
    interval: float

    async def fetch(self, cursor: str | None) -> Batch: ...


class Publisher(Protocol):
    async def publish(self, topic: str, key: str, payload: dict) -> None: ...


class CursorStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS ingestion_cursors (source TEXT PRIMARY KEY, cursor TEXT)"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    def get(self, name: str) -> str | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT cursor FROM ingestion_cursors WHERE source = ?", (name,)
            ).fetchone()
        return row[0] if row else None

    def set(self, name: str, cursor: str | None) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT INTO ingestion_cursors VALUES (?, ?) "
                "ON CONFLICT(source) DO UPDATE SET cursor = excluded.cursor",
                (name, cursor),
            )


class Ingestor:
    def __init__(self, bus: Publisher, cursors: CursorStore):
        self.bus = bus
        self.cursors = cursors
        self.health: dict[str, dict] = {}

    async def publish(self, event: RawEvent) -> None:
        await self.bus.publish(event.topic, event.id, event.model_dump(mode="json"))

    async def poll(self, plugin: SourcePlugin) -> int:
        cursor = await asyncio.to_thread(self.cursors.get, plugin.name)
        result = await plugin.fetch(cursor)
        for event in result.events:
            await self.publish(event)
        if result.cursor != cursor:
            await asyncio.to_thread(self.cursors.set, plugin.name, result.cursor)
        return len(result.events)

    async def run(self, plugins: SourcePlugin | Iterable[SourcePlugin]) -> None:
        if hasattr(plugins, "fetch"):
            await self._run_plugin(plugins)
            return
        async with asyncio.TaskGroup() as group:
            for plugin in plugins:
                group.create_task(self._run_plugin(plugin), name=f"poll:{plugin.name}")

    async def _run_plugin(self, plugin: SourcePlugin) -> None:
        failures = 0
        while True:
            try:
                count = await self.poll(plugin)
                self.health[plugin.name] = {"status": "ready", "last_success_at": datetime.now(UTC).isoformat(),
                                            "last_batch_count": count}
                failures = 0
                delay = plugin.interval
            except Exception as error:  # noqa: BLE001
                failures += 1
                self.health[plugin.name] = {**self.health.get(plugin.name, {}), "status": "retrying",
                                            "error": type(error).__name__, "attempts": failures}
                delay = min(1800, max(plugin.interval, 2 ** min(failures, 10)))
                if isinstance(error, httpx.HTTPStatusError):
                    retry_after = error.response.headers.get("Retry-After", "")
                    if retry_after.isdecimal():
                        delay = max(delay, int(retry_after))
                log.warning(
                    "Source %s poll failed (%s), retrying in %.1fs", plugin.name, type(error).__name__, delay
                )
            await asyncio.sleep(delay * random.uniform(1, 1.1))
