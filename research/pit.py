"""Append-only, bitemporal inputs and observed Level 1 quotes for local research."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from typing import Any, Self
from urllib.parse import urlsplit

import duckdb

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,19}\Z")
_GRAPH_NAMESPACE = "graph.relations"
_TIMES = ("event_at", "published_at", "received_at", "available_at", "signal_at", "order_at", "fill_at")
_PROVENANCE = ("model_version", "data_source", "data_version", "source_url")
_ENVELOPE_COLUMNS = ", ".join((*_TIMES, *_PROVENANCE))
_ENVELOPE_DEFINITION = """
    event_at TIMESTAMP, published_at TIMESTAMP NOT NULL, received_at TIMESTAMP NOT NULL,
    available_at TIMESTAMP NOT NULL, signal_at TIMESTAMP, order_at TIMESTAMP, fill_at TIMESTAMP,
    model_version VARCHAR, data_source VARCHAR NOT NULL, data_version VARCHAR NOT NULL, source_url VARCHAR,
    CHECK (published_at <= available_at AND received_at <= available_at
        AND (event_at IS NULL OR event_at <= available_at)
        AND (signal_at IS NULL OR signal_at <= available_at)
        AND (order_at IS NULL OR order_at <= available_at)
        AND (fill_at IS NULL OR fill_at <= available_at))
"""
_DDL = f"""
CREATE TABLE IF NOT EXISTS pit_versions (
    namespace VARCHAR NOT NULL, entity_key VARCHAR NOT NULL, version_id VARCHAR PRIMARY KEY,
    effective_at TIMESTAMP NOT NULL, supersedes VARCHAR, deleted BOOLEAN NOT NULL,
    payload JSON NOT NULL, {_ENVELOPE_DEFINITION},
    UNIQUE (namespace, entity_key, effective_at, available_at)
);
CREATE INDEX IF NOT EXISTS pit_versions_key ON pit_versions(namespace, entity_key);
CREATE INDEX IF NOT EXISTS pit_versions_predecessor ON pit_versions(supersedes);
CREATE TABLE IF NOT EXISTS pit_quotes (
    quote_key VARCHAR NOT NULL, version_id VARCHAR PRIMARY KEY,
    ticker VARCHAR NOT NULL, timestamp_ns BIGINT NOT NULL,
    bid DOUBLE NOT NULL, ask DOUBLE NOT NULL, bid_size UBIGINT NOT NULL, ask_size UBIGINT NOT NULL,
    feed VARCHAR NOT NULL, realtime BOOLEAN NOT NULL, connection INTEGER NOT NULL,
    conditions VARCHAR[] NOT NULL, provider_time VARCHAR NOT NULL,
    {_ENVELOPE_DEFINITION},
    CHECK (event_at IS NOT NULL AND bid >= 0 AND ask >= 0)
);
CREATE INDEX IF NOT EXISTS pit_quotes_ticker ON pit_quotes(ticker);
"""
_QUOTE_COLUMNS = (
    "quote_key",
    "version_id",
    "ticker",
    "timestamp_ns",
    "bid",
    "ask",
    "bid_size",
    "ask_size",
    "feed",
    "realtime",
    "connection",
    "conditions",
    "provider_time",
)


def _utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Point-in-time records require explicit timezone-aware timestamps")
    return value.astimezone(UTC)


def _db_time(value: datetime | str) -> datetime:
    # DuckDB stores naive UTC timestamps here, avoiding runtime ICU downloads.
    return _utc(value).replace(tzinfo=None)


def _from_db(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None else None


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return _utc(value).isoformat()
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    raise TypeError(f"Unsupported point-in-time value: {type(value).__name__}")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=_json_default)


def _identifier(*parts: Any) -> str:
    return hashlib.sha256(_json(parts).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Availability:
    """The earliest time at which the complete stored version may be used."""

    published_at: datetime
    received_at: datetime
    available_at: datetime
    data_source: str
    data_version: str
    source_url: str | None = None
    event_at: datetime | None = None
    signal_at: datetime | None = None
    order_at: datetime | None = None
    fill_at: datetime | None = None
    model_version: str | None = None

    def __post_init__(self) -> None:
        for name in _TIMES:
            value = getattr(self, name)
            if value is None:
                if name in {"published_at", "received_at", "available_at"}:
                    raise ValueError(f"{name} is required")
            else:
                object.__setattr__(self, name, _utc(value))
        if any(
            getattr(self, name) is not None and getattr(self, name) > self.available_at for name in _TIMES
        ):
            raise ValueError("Available time precedes an input or lifecycle timestamp")
        stages = [value for value in (self.signal_at, self.order_at, self.fill_at) if value is not None]
        if stages != sorted(stages):
            raise ValueError("Signal, order and fill timestamps must be chronological")
        if not self.data_source or not self.data_version:
            raise ValueError("Source and source data version are required")
        if self.source_url:
            url = urlsplit(self.source_url)
            if url.username is not None or url.password is not None:
                raise ValueError("Source URLs cannot contain credentials")

    @property
    def released_at(self) -> datetime:
        return self.published_at

    @property
    def observed_at(self) -> datetime:
        return self.received_at

    def known_at(self, cutoff: datetime | str) -> bool:
        return self.available_at <= _utc(cutoff)


@dataclass(frozen=True, slots=True)
class Version:
    namespace: str
    key: str
    version_id: str
    effective_at: datetime
    payload: dict
    availability: Availability
    supersedes: str | None = None
    deleted: bool = False

    @property
    def available_at(self) -> datetime:
        return self.availability.available_at


@dataclass(frozen=True, slots=True)
class QuoteVersion:
    quote_key: str
    version_id: str
    ticker: str
    timestamp_ns: int
    bid: float
    ask: float
    bid_size: int
    ask_size: int
    feed: str
    realtime: bool
    connection: int
    conditions: tuple[str, ...]
    provider_time: str
    availability: Availability

    @property
    def timestamp(self) -> datetime:
        assert self.availability.event_at is not None
        return self.availability.event_at

    @property
    def received_at(self) -> datetime:
        return self.availability.received_at

    @property
    def available_at(self) -> datetime:
        return self.availability.available_at

    @property
    def source(self) -> str:
        return self.availability.data_source


@dataclass(frozen=True, slots=True)
class QuoteSnapshot:
    path: Path
    sha256: str
    rows: int
    start: datetime
    end: datetime
    as_of: datetime


def _availability_row(row: Mapping[str, Any]) -> Availability:
    return Availability(
        **{
            **{column: _from_db(row[column]) for column in _TIMES},
            **{column: row[column] for column in _PROVENANCE},
        }
    )


def _availability_values(value: Availability) -> list:
    return [
        *(_db_time(getattr(value, key)) if getattr(value, key) is not None else None for key in _TIMES),
        *(getattr(value, key) for key in _PROVENANCE),
    ]


def _version_row(row: Mapping[str, Any]) -> Version:
    return Version(
        row["namespace"],
        row["entity_key"],
        row["version_id"],
        _from_db(row["effective_at"]),
        json.loads(row["payload"]),
        _availability_row(row),
        row["supersedes"],
        row["deleted"],
    )


def _quote_row(row: Mapping[str, Any]) -> QuoteVersion:
    values = {field: row[field] for field in _QUOTE_COLUMNS}
    values["conditions"] = tuple(values["conditions"])
    return QuoteVersion(**values, availability=_availability_row(row))


def _symbol(symbol: str) -> str:
    value = symbol.upper()
    if not _SYMBOL.fullmatch(value):
        raise ValueError(f"Invalid archived quote symbol: {symbol!r}")
    return value


def _epoch_us(timestamp: datetime) -> int:
    elapsed = timestamp - _EPOCH
    return (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds


def _build_quote(quote: Any, availability: Availability | None) -> QuoteVersion:
    if isinstance(quote, QuoteVersion):
        availability = availability or quote.availability
        quote = {**{field: getattr(quote, field) for field in _QUOTE_COLUMNS}, "timestamp": quote.timestamp}
    elif not isinstance(quote, Mapping):
        if not is_dataclass(quote):
            raise TypeError("Expected a mapping or quote dataclass")
        quote = {field.name: getattr(quote, field.name) for field in fields(quote)}
    ticker = _symbol(str(quote.get("ticker") or quote["symbol"]))
    timestamp = _utc(quote.get("timestamp") or quote["event_at"])
    if availability is None:
        received = _utc(quote["received_at"])
        available = _utc(quote.get("available_at") or received)
        availability = Availability(
            published_at=_utc(quote.get("published_at") or timestamp),
            received_at=received,
            available_at=available,
            event_at=timestamp,
            data_source=str(quote.get("data_source") or quote["source"]),
            data_version=str(quote.get("data_version") or "level1-v1"),
            source_url=quote.get("source_url"),
        )
    if availability.event_at is None:
        availability = replace(availability, event_at=timestamp)
    elif timestamp != availability.event_at:
        raise ValueError("Quote event time differs from the availability envelope")
    timestamp_ns = int(quote.get("timestamp_ns") or _epoch_us(timestamp) * 1_000)
    if timestamp_ns // 1_000 != _epoch_us(timestamp):
        raise ValueError("Quote nanosecond timestamp disagrees with the declared event time")
    bid, ask = float(quote["bid"]), float(quote["ask"])
    if not all(math.isfinite(price) and price >= 0 for price in (bid, ask)):
        raise ValueError("Bid and ask must be finite nonnegative observations")
    bid_size, ask_size = int(quote.get("bid_size") or 0), int(quote.get("ask_size") or 0)
    if min(bid_size, ask_size) < 0:
        raise ValueError("Quote sizes cannot be negative")
    feed = str(quote["feed"])
    if not feed:
        raise ValueError("Observed feed is required")
    connection = int(quote.get("connection") or 0)
    conditions = tuple(quote.get("conditions") or ())
    if any(not isinstance(condition, str) for condition in conditions):
        raise ValueError("Quote conditions must be strings")
    provider_time = str(quote.get("provider_time") or "")
    realtime = bool(quote.get("realtime", False))
    # Distinct receipts remain auditable. The event key groups revisions from one feed.
    quote_key = str(
        quote.get("quote_key") or _identifier(ticker, feed, availability.data_source, timestamp_ns)
    )
    content = (
        quote_key,
        ticker,
        timestamp_ns,
        bid,
        ask,
        bid_size,
        ask_size,
        feed,
        realtime,
        connection,
        conditions,
        provider_time,
    )
    version_id = _identifier(*content, asdict(availability))
    return QuoteVersion(
        quote_key,
        version_id,
        ticker,
        timestamp_ns,
        bid,
        ask,
        bid_size,
        ask_size,
        feed,
        realtime,
        connection,
        conditions,
        provider_time,
        availability,
    )


class PointInTimeStore:
    """Single-process DuckDB archive supporting atomic appends and serial reads."""

    def __init__(self, path: str | Path = ":memory:", *, memory_limit: str = "256MiB") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._db = duckdb.connect(str(path), config={"memory_limit": memory_limit, "threads": 2})
        self._db.execute(_DDL)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN TRANSACTION")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _rows(self, query: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            result = self._db.execute(query, list(params))
            columns = [item[0] for item in result.description]
            return [dict(zip(columns, values, strict=True)) for values in result.fetchall()]

    def put_version(
        self,
        namespace: str,
        key: str,
        payload: Mapping[str, Any],
        availability: Availability,
        *,
        effective_at: datetime | str | None = None,
        supersedes: str | None = None,
        deleted: bool = False,
    ) -> Version:
        if not namespace or not key:
            raise ValueError("Namespace and entity key are required")
        effective = _utc(effective_at or availability.published_at)
        body = _json(dict(payload))
        version_id = _identifier(namespace, key, body, asdict(availability), effective, supersedes, deleted)
        with self._transaction():
            exact = self._rows("SELECT * FROM pit_versions WHERE version_id=?", [version_id])
            if exact:
                return _version_row(exact[0])
            if supersedes is not None:
                predecessor = self._rows("SELECT * FROM pit_versions WHERE version_id=?", [supersedes])
                if not predecessor or (predecessor[0]["namespace"], predecessor[0]["entity_key"]) != (
                    namespace,
                    key,
                ):
                    raise ValueError("Superseded revision has a different or unknown identity")
                if predecessor[0]["available_at"] >= _db_time(availability.available_at):
                    raise ValueError("A replacement version must become available after its predecessor")
            conflict = self._rows(
                """
                SELECT version_id FROM pit_versions
                WHERE namespace=? AND entity_key=? AND effective_at=? AND available_at=?
                """,
                [namespace, key, _db_time(effective), _db_time(availability.available_at)],
            )
            if conflict:
                raise ValueError("Conflicting revisions have the same effective and availability times")
            placeholders = ", ".join("?" for _ in range(7 + len(_TIMES) + len(_PROVENANCE)))
            self._db.execute(
                f"INSERT INTO pit_versions VALUES ({placeholders})",
                [
                    namespace,
                    key,
                    version_id,
                    _db_time(effective),
                    supersedes,
                    deleted,
                    body,
                    *_availability_values(availability),
                ],
            )
        return Version(
            namespace, key, version_id, effective, json.loads(body), availability, supersedes, deleted
        )

    def scan_as_of(
        self,
        namespace: str,
        at: datetime | str,
        *,
        effective_at: datetime | str | None = None,
        keys: Iterable[str] | None = None,
        include_deleted: bool = False,
    ) -> list[Version]:
        known = _db_time(at)
        valid = _db_time(effective_at) if effective_at is not None else known
        condition = """
            current.namespace=? AND current.available_at<=? AND current.effective_at<=?
            AND NOT EXISTS (
                SELECT 1 FROM pit_versions AS replacement WHERE replacement.supersedes=current.version_id
                AND replacement.available_at<=? AND replacement.effective_at<=?
            )
        """
        params: list[Any] = [namespace, known, valid, known, valid]
        if keys is not None:
            keys = sorted(set(keys))
            if not keys:
                return []
            condition += " AND entity_key IN (SELECT unnest(?))"
            params.append(keys)
        rows = self._rows(
            f"""
            SELECT * FROM (
                SELECT current.* FROM pit_versions AS current WHERE {condition}
                QUALIFY row_number() OVER (
                    PARTITION BY entity_key ORDER BY effective_at DESC, available_at DESC
                ) = 1
            ) WHERE (? OR NOT deleted)
            ORDER BY entity_key
            """,
            [*params, include_deleted],
        )
        return [_version_row(row) for row in rows]

    def as_of(
        self,
        namespace: str,
        key: str,
        at: datetime | str,
        *,
        effective_at: datetime | str | None = None,
        include_deleted: bool = False,
    ) -> Version | None:
        rows = self.scan_as_of(
            namespace,
            at,
            effective_at=effective_at,
            keys=[key],
            include_deleted=include_deleted,
        )
        return rows[0] if rows else None

    def version(self, version_id: str) -> Version | None:
        rows = self._rows("SELECT * FROM pit_versions WHERE version_id=?", [version_id])
        return _version_row(rows[0]) if rows else None

    def put_relation(
        self,
        source: str,
        relation: str,
        target: str,
        properties: Mapping[str, Any],
        availability: Availability,
        *,
        effective_at: datetime | str | None = None,
        active: bool = True,
        supersedes: str | None = None,
    ) -> Version:
        if not all((source, relation, target)):
            raise ValueError("Relationship endpoints and kind are required")
        return self.put_version(
            _GRAPH_NAMESPACE,
            _identifier(source, relation, target),
            {"source": source, "relation": relation, "target": target, "properties": dict(properties)},
            availability,
            effective_at=effective_at,
            supersedes=supersedes,
            deleted=not active,
        )

    def relations_as_of(
        self,
        at: datetime | str,
        *,
        source: str | None = None,
        relation: str | None = None,
        target: str | None = None,
        effective_at: datetime | str | None = None,
    ) -> list[Version]:
        key = [_identifier(source, relation, target)] if all((source, relation, target)) else None
        rows = self.scan_as_of(_GRAPH_NAMESPACE, at, effective_at=effective_at, keys=key)
        filters = {"source": source, "relation": relation, "target": target}
        return [
            row
            for row in rows
            if all(value is None or row.payload[name] == value for name, value in filters.items())
        ]

    def _insert_quotes(self, rows: Iterable[QuoteVersion]) -> None:
        columns = ", ".join((*_QUOTE_COLUMNS, _ENVELOPE_COLUMNS))
        placeholders = ", ".join("?" for _ in range(len(_QUOTE_COLUMNS) + len(_TIMES) + len(_PROVENANCE)))
        values = [
            [*(getattr(row, field) for field in _QUOTE_COLUMNS), *_availability_values(row.availability)]
            for row in rows
        ]
        if values:
            self._db.executemany(
                f"INSERT INTO pit_quotes ({columns}) VALUES ({placeholders}) ON CONFLICT(version_id) DO NOTHING",
                values,
            )

    def put_quote(self, quote: Any, availability: Availability | None = None) -> QuoteVersion:
        row = _build_quote(quote, availability)
        with self._transaction():
            self._insert_quotes([row])
        return row

    def put_quotes(self, quotes: Iterable[Any]) -> int:
        with self._transaction():
            before = self._db.execute("SELECT count(*) FROM pit_quotes").fetchone()[0]
            self._insert_quotes(_build_quote(quote, None) for quote in quotes)
            return self._db.execute("SELECT count(*) FROM pit_quotes").fetchone()[0] - before

    def _quote_condition(
        self,
        at: datetime | str,
        start: datetime | str | None,
        end: datetime | str | None,
        symbols: Iterable[str] | None,
        *,
        feed: str | None = None,
        data_source: str | None = None,
    ) -> tuple[str, list]:
        condition = ["available_at<=?"]
        params: list[Any] = [_db_time(at)]
        if start is not None:
            condition.append("event_at>=?")
            params.append(_db_time(start))
        if end is not None:
            condition.append("event_at<?")
            params.append(_db_time(end))
        if symbols is not None:
            tickers = sorted({_symbol(symbol) for symbol in symbols})
            if tickers:
                condition.append("ticker IN (SELECT unnest(?))")
                params.append(tickers)
            else:
                condition.append("FALSE")
        for column, value in (("feed", feed), ("data_source", data_source)):
            if value is not None:
                condition.append(f"{column}=?")
                params.append(value)
        return " AND ".join(condition), params

    def quotes_as_of(
        self,
        at: datetime | str,
        *,
        symbols: Iterable[str] | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        feed: str | None = None,
        data_source: str | None = None,
        latest_only: bool = False,
        limit: int | None = None,
    ) -> list[QuoteVersion]:
        condition, params = self._quote_condition(at, start, end, symbols, feed=feed, data_source=data_source)
        base = f"""
            SELECT * FROM pit_quotes WHERE {condition}
            QUALIFY row_number() OVER (
                PARTITION BY quote_key ORDER BY available_at DESC, received_at DESC, version_id
            ) = 1
        """
        if latest_only:
            base = f"""
                SELECT * FROM ({base})
                QUALIFY row_number() OVER (
                    PARTITION BY ticker ORDER BY timestamp_ns DESC, available_at DESC, version_id
                ) = 1
            """
        suffix = " ORDER BY timestamp_ns, ticker, quote_key, version_id"
        if limit is not None:
            if limit < 0:
                raise ValueError("Quote limit cannot be negative")
            suffix += " LIMIT ?"
            params.append(limit)
        return [_quote_row(row) for row in self._rows(base + suffix, params)]

    def quote_versions(
        self,
        at: datetime | str,
        *,
        symbols: Iterable[str] | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        feed: str | None = None,
        data_source: str | None = None,
        limit: int | None = None,
    ) -> list[QuoteVersion]:
        """Read all observed revisions in decision-time order for a time-stepped replay."""
        condition, params = self._quote_condition(at, start, end, symbols, feed=feed, data_source=data_source)
        sql = f"""
            SELECT * FROM pit_quotes WHERE {condition}
            ORDER BY available_at,received_at,timestamp_ns,ticker,quote_key,version_id
        """
        if limit is not None:
            if limit < 0:
                raise ValueError("Quote limit cannot be negative")
            sql += " LIMIT ?"
            params.append(limit)
        return [_quote_row(row) for row in self._rows(sql, params)]

    def export_quotes_parquet(
        self,
        path: str | Path,
        start: datetime | str,
        end: datetime | str,
        *,
        as_of: datetime | str,
        symbols: Iterable[str] | None = None,
    ) -> QuoteSnapshot:
        """Publish a new Parquet file containing all observations known by the cutoff."""
        path = Path(path).absolute()
        start, end, as_of = _utc(start), _utc(end), _utc(as_of)
        if start >= end:
            raise ValueError("Quote export requires a nonempty half-open interval")
        if path.exists():
            raise FileExistsError(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        condition, params = self._quote_condition(as_of, start, end, symbols)
        with TemporaryDirectory(dir=path.parent, prefix=".quotes-") as tempdir:
            temporary = Path(tempdir) / "quotes.parquet"
            target = "'" + str(temporary).replace("'", "''") + "'"
            with self._lock:
                count = self._db.execute(
                    f"""
                    COPY (SELECT * FROM pit_quotes WHERE {condition}
                          ORDER BY timestamp_ns,ticker,quote_key,available_at,version_id)
                    TO {target} (FORMAT PARQUET, COMPRESSION ZSTD)
                    """,
                    params,
                ).fetchone()[0]
            with temporary.open("rb") as reader:
                digest = hashlib.file_digest(reader, "sha256").hexdigest()
            # Atomic, and an existing snapshot is never replaced.
            os.link(temporary, path)
        return QuoteSnapshot(path, digest, count, start, end, as_of)

    def import_quotes_parquet(self, path: str | Path, *, sha256: str | None = None) -> int:
        """Replay an archive's original times, validating its envelope and row identities."""
        path = Path(path).absolute()
        if sha256 is not None:
            with path.open("rb") as reader:
                digest = hashlib.file_digest(reader, "sha256").hexdigest()
            if digest.lower() != sha256.lower():
                raise ValueError("Quote snapshot SHA-256 mismatch")
        columns = ", ".join((*_QUOTE_COLUMNS, _ENVELOPE_COLUMNS))
        with duckdb.connect(":memory:", config={"threads": 1}) as reader, self._transaction():
            source = reader.execute(f"SELECT {columns} FROM read_parquet(?)", [str(path)])
            names = [item[0] for item in source.description]
            before = self._db.execute("SELECT count(*) FROM pit_quotes").fetchone()[0]
            while rows := source.fetchmany(1_000):
                batch: list[QuoteVersion] = []
                for values in rows:
                    archived = _quote_row(dict(zip(names, values, strict=True)))
                    verified = _build_quote(archived, archived.availability)
                    if verified.version_id != archived.version_id:
                        raise ValueError("Quote snapshot row does not match its version ID")
                    batch.append(verified)
                self._insert_quotes(batch)
            return self._db.execute("SELECT count(*) FROM pit_quotes").fetchone()[0] - before
