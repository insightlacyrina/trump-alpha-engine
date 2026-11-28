from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.structs import ConsumerRecord, TopicPartition

from app.state import encode
from common.models import RawEvent

LOGGER = logging.getLogger(__name__)
RAW_TOPICS = ("raw.social", "raw.policy", "raw.sec", "raw.media")
TOPICS = (*RAW_TOPICS, "enriched.signals", "trade.proposals")


@dataclass
class Message:
    identity: str
    topic: str
    payload: str
    position: ConsumerRecord | int


class KafkaBus:
    def __init__(self, bootstrap: str) -> None:
        self.bootstrap = bootstrap
        self.producer: AIOKafkaProducer | None = None
        self.consumer: AIOKafkaConsumer | None = None

    @asynccontextmanager
    async def start(self) -> AsyncIterator[KafkaBus]:
        self.producer = AIOKafkaProducer(
            bootstrap_servers=self.bootstrap, enable_idempotence=True, max_request_size=10 * 1024**2,
        )
        self.consumer = AIOKafkaConsumer(
            *RAW_TOPICS, bootstrap_servers=self.bootstrap, group_id="trump-alpha-engine-v1",
            enable_auto_commit=False, auto_offset_reset="earliest", max_poll_records=32,
            max_partition_fetch_bytes=10 * 1024**2,
        )
        try:
            await self.producer.start()
            await self.consumer.start()
            yield self
        finally:
            await self.consumer.stop()
            await self.producer.stop()

    async def publish(self, topic: str, key: str, payload: dict) -> None:
        if not self.producer or topic not in TOPICS:
            raise ValueError("Kafka publisher unavailable or topic unknown")
        await asyncio.wait_for(self.producer.send_and_wait(topic, encode(payload).encode(), key=key.encode()), 20)

    async def messages(self) -> AsyncIterator[Message]:
        assert self.consumer
        async for item in self.consumer:
            identity = f"{item.topic}:{item.partition}:{item.offset}"
            yield Message(identity, item.topic, (item.value or b"").decode(errors="replace"), item)

    async def acknowledge(self, message: Message) -> None:
        assert self.consumer and isinstance(message.position, ConsumerRecord)
        item = message.position
        await self.consumer.commit({TopicPartition(item.topic, item.partition): item.offset + 1})


class SQLiteBus:
    """Durable standalone broker with the same topic and acknowledgement interfaces."""

    def __init__(self, path: Path) -> None:
        import sqlite3

        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS bus (
                seq INTEGER PRIMARY KEY, topic TEXT, key TEXT, payload TEXT, ack INTEGER NOT NULL DEFAULT 0,
                UNIQUE(topic,key)
            )
        """)
        self.db.execute("CREATE INDEX IF NOT EXISTS bus_unacked ON bus(ack,topic,seq)")

    @asynccontextmanager
    async def start(self) -> AsyncIterator[SQLiteBus]:
        try:
            yield self
        finally:
            self.db.close()

    async def publish(self, topic: str, key: str, payload: dict) -> None:
        if topic not in TOPICS:
            raise ValueError("Unknown topic")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO bus(topic,key,payload) VALUES (?,?,?)",
                            (topic, key, encode(payload)))

    async def messages(self) -> AsyncIterator[Message]:
        while True:
            for message in self.unread():
                yield message
            await asyncio.sleep(0.2)

    def unread(self) -> list[Message]:
        rows = self.db.execute("""
            SELECT seq,topic,payload FROM bus
            WHERE ack=0 AND topic IN ('raw.social','raw.policy','raw.sec','raw.media') ORDER BY seq LIMIT 32
        """).fetchall()
        return [Message(f"sqlite:{seq}", topic, raw, seq) for seq, topic, raw in rows]

    async def acknowledge(self, message: Message) -> None:
        with self.db:
            self.db.execute("UPDATE bus SET ack=1 WHERE seq=?", (message.position,))

    async def inject(self, event: RawEvent) -> None:
        await self.publish(event.topic, event.id, json.loads(event.model_dump_json()))
