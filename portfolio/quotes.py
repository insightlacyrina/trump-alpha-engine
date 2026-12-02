from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

LOG = logging.getLogger(__name__)
SNAPSHOTS = "https://data.alpaca.markets/v2/stocks/snapshots"
STREAM = "wss://stream.data.alpaca.markets/v2"
TickerPattern = re.compile(r"^[A-Z][A-Z0-9.-]{0,11}$")
TimestampPattern = re.compile(r"\.([0-9]{1,9})(?:Z|[+-]\d\d:\d\d)$")
DEFAULT_MAX_AGE = timedelta(seconds=3)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
Feed = Literal["iex", "sip"]
Source = Literal["alpaca_ws", "alpaca_rest"]
# R denotes a regular quote. Other tape-specific conditions are display-only.
REGULAR_CONDITIONS = frozenset({"R", " "})


@dataclass(frozen=True, slots=True)
class Quote:
    ticker: str
    timestamp: datetime
    bid: float
    ask: float
    source: Source
    feed: Feed
    realtime: bool
    connection: int
    received_at: datetime
    bid_size: int = 0
    ask_size: int = 0
    conditions: tuple[str, ...] = ()
    provider_time: str = ""
    timestamp_ns: int = 0

    def fresh(self, now: datetime, max_age: timedelta = DEFAULT_MAX_AGE) -> bool:
        return timedelta(0) <= now - self.timestamp <= max_age and self.received_at <= now

    def fillable(self, now: datetime, max_age: timedelta = DEFAULT_MAX_AGE) -> bool:
        return (
            self.source == "alpaca_ws"
            and self.realtime
            and self.fresh(now, max_age)
            and 0 < self.bid <= self.ask
            and self.bid_size > 0
            and self.ask_size > 0
            and bool(self.conditions)
            and REGULAR_CONDITIONS.issuperset(self.conditions)
        )


class StreamRejected(Exception):
    pass


def alpaca_headers(key: str, secret: str) -> dict[str, str]:
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def _quote(
    ticker: str, row: dict, now: datetime, *, source: Source, feed: Feed, connection: int
) -> Quote | None:
    try:
        raw_time = row["t"]
        time = datetime.fromisoformat(raw_time)
        bid, ask = float(row["bp"]), float(row["ap"])
        bid_size, ask_size = int(row.get("bs") or 0), int(row.get("as") or 0)
        raw_conditions = row.get("c")
        conditions = (
            tuple(raw_conditions)
            if isinstance(raw_conditions, list) and all(isinstance(value, str) for value in raw_conditions)
            else ()
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not time.tzinfo or min(bid_size, ask_size) < 0 or not all(
        math.isfinite(price) and price >= 0 for price in (bid, ask)
    ):
        return None
    time = time.astimezone(UTC)
    elapsed = time.replace(microsecond=0) - EPOCH
    whole_seconds = elapsed.days * 86400 + elapsed.seconds
    fraction = TimestampPattern.search(raw_time)
    fraction_ns = int(fraction.group(1).ljust(9, "0")) if fraction else 0
    return Quote(
        ticker,
        time,
        bid,
        ask,
        source,
        feed,
        True,
        connection,
        now,
        bid_size,
        ask_size,
        conditions,
        raw_time,
        whole_seconds * 1_000_000_000 + fraction_ns,
    )


class LiveQuotes:
    """One read-only Alpaca socket with dynamic, bounded US stock quote subscriptions."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        key: str,
        secret: str,
        *,
        feed: Feed = "iex",
        max_symbols: int | None = None,
        snapshot_interval: float = 15,
        snapshot_max_age: timedelta = DEFAULT_MAX_AGE,
        clock: Callable[[], datetime] | None = None,
        socket_factory=connect,
        retry_seconds: float = 1.0,
    ):
        if feed not in {"iex", "sip"}:
            raise ValueError("Expected a real-time Alpaca iex or sip feed")
        if max_symbols is not None and max_symbols < 1:
            raise ValueError("max_symbols must be positive")
        self.client = client
        self._key = key
        self._secret = secret
        self.feed = feed
        self.max_symbols = min(30, max_symbols or 30) if feed == "iex" else max_symbols
        self.snapshot_interval = snapshot_interval
        self.snapshot_max_age = snapshot_max_age
        self._clock = clock or (lambda: datetime.now(UTC))
        self._connect = socket_factory
        self._retry_seconds = retry_seconds
        self.connection = 0
        self.connected = False
        self.last_message_at: datetime | None = None
        self.last_error: str | None = None
        self.snapshot_error: str | None = None
        self.wanted: tuple[str, ...] = ()
        self.overflow: tuple[str, ...] = ()
        self.active: set[str] = set()
        self._stream: dict[str, Quote] = {}
        self._snapshots: dict[str, Quote] = {}
        self._changed = asyncio.Event()

    async def set_symbols(self, symbols: Iterable[str]) -> tuple[str, ...]:
        ordered = tuple(dict.fromkeys(str(symbol).upper() for symbol in symbols))
        if any(not TickerPattern.fullmatch(symbol) for symbol in ordered):
            raise ValueError("Invalid US stock symbol")
        selected = ordered[: self.max_symbols]
        self.overflow = ordered[len(selected) :]
        if selected != self.wanted:
            for removed in set(self.wanted).difference(selected):
                self._stream.pop(removed, None)
                self._snapshots.pop(removed, None)
            self.wanted = selected
            self._changed.set()
        return self.wanted

    def latest(self, ticker: str) -> Quote | None:
        ticker = ticker.upper()
        now = self._clock()
        live = self._stream.get(ticker)
        if live and live.fresh(now):
            return live
        snapshot = self._snapshots.get(ticker)
        if snapshot and snapshot.fresh(now, self.snapshot_max_age):
            return snapshot
        return live

    def fillable(
        self,
        ticker: str,
        now: datetime,
        max_age: timedelta = DEFAULT_MAX_AGE,
    ) -> Quote | None:
        current = self.observed(ticker, now)
        return current if current is not None and current.fillable(now, max_age) else None

    def observed(self, ticker: str, now: datetime) -> Quote | None:
        """Current live observation, including withdrawn or otherwise unfillable BBOs."""
        ticker = ticker.upper()
        if not self.connected or ticker not in self.active or ticker not in self.wanted:
            return None
        current = self._stream.get(ticker)
        if current and current.connection == self.connection and current.timestamp <= current.received_at <= now:
            return current
        return None

    def health(self) -> dict:
        return {
            "feed": self.feed,
            "connected": self.connected,
            "generation": self.connection,
            "subscribed": sorted(self.active),
            "wanted": list(self.wanted),
            "overflow": list(self.overflow),
            "last_message_at": self.last_message_at.isoformat() if self.last_message_at else None,
            "last_error": self.last_error,
            "snapshot_error": self.snapshot_error,
        }

    async def run(self) -> None:
        failures = 0
        while True:
            if not self.wanted:
                self._changed.clear()
                await self._changed.wait()
                continue
            start = asyncio.get_running_loop().time()
            try:
                await self._session()
            except (WebSocketException, OSError, TimeoutError, ValueError, StreamRejected) as error:
                self.last_error = str(error) if isinstance(error, StreamRejected) else type(error).__name__
                LOG.warning("Alpaca %s quote stream restarted (%s)", self.feed, self.last_error)
            finally:
                self.connected = False
                self.active.clear()
            if asyncio.get_running_loop().time() - start >= 30:
                failures = 0
            failures = min(failures + 1, 7)
            delay = min(60, self._retry_seconds * (2 ** (failures - 1)))
            await asyncio.sleep(delay * random.uniform(0.9, 1.1))

    async def _session(self) -> None:
        async with self._connect(
            f"{STREAM}/{self.feed}",
            open_timeout=8,
            close_timeout=2,
            ping_interval=15,
            ping_timeout=10,
            max_queue=16,
            max_size=2_000_000,
            proxy=None,
        ) as socket:
            await self._expect(socket, "connected")
            await socket.send(json.dumps({"action": "auth", "key": self._key, "secret": self._secret}))
            await self._expect(socket, "authenticated")
            self.connection += 1
            self.connected = True
            self.last_error = None
            self._stream.clear()
            self.active.clear()
            self._snapshots.clear()
            self._changed.set()
            snapshots = asyncio.create_task(self._recover_snapshots(), name="quote-gap-rest")
            try:
                await self._follow(socket)
            finally:
                self.connected = False
                snapshots.cancel()
                with suppress(asyncio.CancelledError):
                    await snapshots

    async def _expect(self, socket, message: str) -> None:
        records = await asyncio.wait_for(self._receive(socket), 8)
        if not any(row.get("T") == "success" and row.get("msg") == message for row in records):
            raise StreamRejected(f"unexpected Alpaca {message} response")

    async def _receive(self, socket) -> list[dict]:
        records = json.loads(await socket.recv())
        if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
            raise ValueError("Invalid Alpaca stream message")
        self.last_message_at = self._clock()
        for row in records:
            if row.get("T") == "error":
                code = row.get("code")
                raise StreamRejected(f"Alpaca error {code}" if isinstance(code, int) else "Alpaca error")
        return records

    async def _follow(self, socket) -> None:
        sent: set[str] = set()
        receiver = asyncio.create_task(self._receive(socket), name="quote-receive")
        change = asyncio.create_task(self._changed.wait(), name="quote-reconcile")
        try:
            while True:
                complete, _ = await asyncio.wait((receiver, change), return_when=asyncio.FIRST_COMPLETED)
                if receiver in complete:
                    for row in receiver.result():
                        self._process(row, sent)
                    receiver = asyncio.create_task(self._receive(socket), name="quote-receive")
                if change in complete:
                    self._changed.clear()
                    desired = set(self.wanted)
                    for action, symbols in (("unsubscribe", sent - desired), ("subscribe", desired - sent)):
                        if symbols:
                            await socket.send(json.dumps({"action": action, "quotes": sorted(symbols)}))
                    sent = desired
                    change = asyncio.create_task(self._changed.wait(), name="quote-reconcile")
        finally:
            for task in (receiver, change):
                task.cancel()
            await asyncio.gather(receiver, change, return_exceptions=True)

    def _process(self, row: dict, sent: set[str]) -> None:
        if row.get("T") == "subscription":
            symbols = row.get("quotes")
            if isinstance(symbols, list):
                self.active = {symbol for symbol in symbols if isinstance(symbol, str)} & sent
        if row.get("T") != "q":
            return
        ticker = row.get("S")
        if not isinstance(ticker, str) or ticker not in sent or ticker not in self.wanted:
            return
        quote = _quote(
            ticker, row, self._clock(), source="alpaca_ws", feed=self.feed, connection=self.connection
        )
        existing = self._stream.get(ticker)
        if quote and (not existing or existing.timestamp_ns <= quote.timestamp_ns):
            self._stream[ticker] = quote

    async def _recover_snapshots(self) -> None:
        while True:
            now = self._clock()
            lacking = [ticker for ticker in self.wanted if not self.fillable(ticker, now)]
            for offset in range(0, len(lacking), 100):
                try:
                    await self._request_snapshots(lacking[offset : offset + 100])
                    self.snapshot_error = None
                except (httpx.HTTPError, ValueError, TypeError) as error:
                    self.snapshot_error = type(error).__name__
            await asyncio.sleep(self.snapshot_interval)

    async def _request_snapshots(self, symbols: list[str]) -> None:
        response = await self.client.get(
            SNAPSHOTS,
            params={"symbols": ",".join(symbols), "feed": self.feed},
            headers=alpaca_headers(self._key, self._secret),
            follow_redirects=False,
        )
        response.raise_for_status()
        now = self._clock()
        data = response.json()
        if not isinstance(data, dict):
            raise TypeError("Invalid Alpaca snapshot envelope")
        for symbol in symbols:
            snapshot = data.get(symbol)
            row = snapshot.get("latestQuote") if isinstance(snapshot, dict) else None
            if not isinstance(row, dict) or symbol not in self.wanted:
                continue
            quote = _quote(symbol, row, now, source="alpaca_rest", feed=self.feed, connection=self.connection)
            if quote and quote.fresh(now, self.snapshot_max_age):
                self._snapshots[symbol] = quote
