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
    key: str | None = None


class KafkaBus:
    def __init__(self, bootstrap: str, *, topics: tuple[str, ...] = RAW_TOPICS,
                 group: str = "trump-alpha-engine-v1", read_only: bool = False,
                 username: str = "", password: str = "", allow_plaintext: bool = False) -> None:
        self.bootstrap = bootstrap
        self.topics = topics
        self.group = group
        self.read_only = read_only
        self.producer: AIOKafkaProducer | None = None
        self.consumer: AIOKafkaConsumer | None = None
        self.pending: ConsumerRecord | None = None
        if username and password:
            self.authentication = {
                "security_protocol": "SASL_PLAINTEXT", "sasl_mechanism": "SCRAM-SHA-256",
                "sasl_plain_username": username, "sasl_plain_password": password,
            }
        elif not username and not password and allow_plaintext:
            self.authentication = {}
        else:
            raise ValueError("Kafka requires SCRAM credentials for this service")

    @asynccontextmanager
    async def start(self) -> AsyncIterator[KafkaBus]:
        if not self.read_only:
            self.producer = AIOKafkaProducer(
                bootstrap_servers=self.bootstrap, enable_idempotence=True, max_request_size=10 * 1024**2,
                **self.authentication,
            )
        self.consumer = AIOKafkaConsumer(
            *self.topics, bootstrap_servers=self.bootstrap, group_id=self.group,
            enable_auto_commit=False, auto_offset_reset="earliest", max_poll_records=32,
            max_partition_fetch_bytes=10 * 1024**2, **self.authentication,
        )
        try:
            if self.producer:
                await self.producer.start()
            await self.consumer.start()
            yield self
        finally:
            await self.consumer.stop()
            if self.producer:
                await self.producer.stop()

    async def publish(self, topic: str, key: str, payload: dict) -> None:
        if not self.producer or topic not in TOPICS:
            raise ValueError("Kafka publisher unavailable or topic unknown")
        await asyncio.wait_for(self.producer.send_and_wait(topic, encode(payload).encode(), key=key.encode()), 20)

    async def messages(self) -> AsyncIterator[Message]:
        assert self.consumer
        while True:
            # Kafka advances the fetch position before the durable inbox commits.
            # A restarted handler must never acknowledge a later record over a failed one.
            if self.pending is not None:
                failed = self.pending
                partition = TopicPartition(failed.topic, failed.partition)
                if partition in self.consumer.assignment():
                    committed = await self.consumer.committed(partition)
                    if (committed is None or committed <= failed.offset) and partition in self.consumer.assignment():
                        self.consumer.seek(partition, failed.offset)
                self.pending = None
            item = await self.consumer.getone()
            self.pending = item
            identity = f"{item.topic}:{item.partition}:{item.offset}"
            key = item.key.decode(errors="replace") if item.key else None
            yield Message(identity, item.topic, (item.value or b"").decode(errors="replace"), item, key)

    async def acknowledge(self, message: Message) -> None:
        assert self.consumer and isinstance(message.position, ConsumerRecord)
        item = message.position
        if item is not self.pending:
            raise ValueError("Kafka acknowledgement does not match the current record")
        await self.consumer.commit({TopicPartition(item.topic, item.partition): item.offset + 1})
        self.pending = None


class SQLiteBus:
    """Durable standalone broker with the same topic and acknowledgement interfaces."""

    def __init__(self, path: Path, *, topics: tuple[str, ...] = RAW_TOPICS) -> None:
        import sqlite3

        self.topics = topics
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
        marks = ",".join("?" for _ in self.topics)
        rows = self.db.execute(
            f"SELECT seq,topic,payload,key FROM bus WHERE ack=0 AND topic IN ({marks}) ORDER BY seq LIMIT 32",
            self.topics,
        ).fetchall()
        return [Message(f"sqlite:{seq}", topic, raw, seq, key) for seq, topic, raw, key in rows]

    async def acknowledge(self, message: Message) -> None:
        with self.db:
            self.db.execute("UPDATE bus SET ack=1 WHERE seq=?", (message.position,))

    async def inject(self, event: RawEvent) -> None:
        await self.publish(event.topic, event.id, json.loads(event.model_dump_json()))
