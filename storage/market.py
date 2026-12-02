"""DuckDB market history, event studies, and simulated trade records."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock

import duckdb

_HORIZONS = ("1h", "1d", "5d")
_SIGNAL_DATES = ("issued_at", "entry_at", "due_1h", "due_1d", "due_5d", "check_after")
_OBSERVATION_DATES = ("due_at", "observed_at")
_JOB_DATES = ("occurred_at", "check_after")
_ENTRY_KEYS = ("entry_at", "entry_price", "entry_benchmark", "due_1h", "due_1d", "due_5d")
_DDL = """
CREATE TABLE IF NOT EXISTS market_snapshots(
    symbol VARCHAR NOT NULL,
    timestamp TIMESTAMP NOT NULL,
    available_at TIMESTAMP NOT NULL,
    open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE NOT NULL,
    volume DOUBLE, source VARCHAR, received_at TIMESTAMP,
    PRIMARY KEY(symbol, timestamp, available_at)
);
CREATE TABLE IF NOT EXISTS event_studies(
    event_id VARCHAR NOT NULL,
    ticker VARCHAR NOT NULL,
    occurred_at TIMESTAMP NOT NULL,
    car_1h DOUBLE, car_1d DOUBLE, car_5d DOUBLE,
    available_1h TIMESTAMP, available_1d TIMESTAMP, available_5d TIMESTAMP,
    benchmark VARCHAR, methodology VARCHAR, tags VARCHAR[],
    verified_1h JSON, verified_1d JSON, verified_5d JSON,
    PRIMARY KEY(event_id, ticker)
);
CREATE TABLE IF NOT EXISTS iv_baselines(
    ticker VARCHAR NOT NULL,
    timestamp TIMESTAMP NOT NULL,
    expiry DATE NOT NULL,
    implied_volatility DOUBLE NOT NULL,
    source VARCHAR NOT NULL,
    PRIMARY KEY(ticker, timestamp, expiry, source)
);
CREATE TABLE IF NOT EXISTS paper_signal_ids(
    signal_id VARCHAR PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS paper_signals(
    signal_id VARCHAR PRIMARY KEY REFERENCES paper_signal_ids(signal_id),
    ticker VARCHAR NOT NULL,
    issued_at TIMESTAMP NOT NULL,
    check_after TIMESTAMP NOT NULL,
    done BOOLEAN NOT NULL,
    payload JSON NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_observations(
    signal_id VARCHAR NOT NULL REFERENCES paper_signal_ids(signal_id),
    horizon VARCHAR NOT NULL CHECK (horizon IN ('1h', '1d', '5d')),
    observed_at TIMESTAMP NOT NULL,
    payload JSON NOT NULL,
    PRIMARY KEY(signal_id, horizon)
);
CREATE TABLE IF NOT EXISTS study_jobs(
    event_id VARCHAR NOT NULL,
    ticker VARCHAR NOT NULL,
    occurred_at TIMESTAMP NOT NULL,
    check_after TIMESTAMP NOT NULL,
    done BOOLEAN NOT NULL,
    payload JSON NOT NULL,
    PRIMARY KEY(event_id, ticker)
);
CREATE INDEX IF NOT EXISTS paper_schedule ON paper_signals(check_after);
CREATE INDEX IF NOT EXISTS study_schedule ON study_jobs(check_after);
"""


def _utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Market records require an explicit timezone")
    return value.astimezone(UTC)


def _db_time(value: datetime | str) -> datetime:
    # Store UTC wall-clock values; no downloadable ICU extension is needed.
    return _utc(value).replace(tzinfo=None)


def _utc_row(row: dict) -> dict:
    return {
        key: value.replace(tzinfo=UTC) if isinstance(value, datetime) else value for key, value in row.items()
    }


def _json_datetime(value: object) -> str:
    if isinstance(value, datetime):
        return _utc(value).isoformat()
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def _payload(row: dict, date_keys: Iterable[str]) -> str:
    normalized = {**row}
    for key in date_keys:
        if normalized.get(key) is not None:
            normalized[key] = _utc(normalized[key])
    return json.dumps(normalized, default=_json_datetime, allow_nan=False)


def _load_payload(value: str, date_keys: Iterable[str]) -> dict:
    row = json.loads(value)
    for key in date_keys:
        if row.get(key) is not None:
            row[key] = _utc(row[key])
    return row


class MarketStore:
    def __init__(self, path: str | Path = ":memory:", *, memory_limit: str = "256MiB") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._conn = duckdb.connect(str(path), config={"threads": 2, "memory_limit": memory_limit})
        self._conn.execute(_DDL)
        self._conn.execute("ALTER TABLE market_snapshots ADD COLUMN IF NOT EXISTS received_at TIMESTAMP")
        for horizon in _HORIZONS:
            self._conn.execute(f"ALTER TABLE event_studies ADD COLUMN IF NOT EXISTS verified_{horizon} JSON")

    def _rows(self, sql: str, params: list | None = None) -> list[dict]:
        with self._lock:
            result = self._conn.execute(sql, params or [])
            columns = [column[0] for column in result.description]
            return [_utc_row(dict(zip(columns, row, strict=True))) for row in result.fetchall()]

    def _payload_rows(self, sql: str, params: list, date_keys: Iterable[str]) -> list[dict]:
        return [_load_payload(row["payload"], date_keys) for row in self._rows(sql, params)]

    def write_quotes(self, rows: Iterable[dict]) -> None:
        latest = []
        ingested_at = datetime.now(UTC)
        for row in rows:
            timestamp = _db_time(row["timestamp"])
            received_at = _db_time(row.get("received_at") or row.get("available_at") or ingested_at)
            available_at = _db_time(row.get("available_at") or received_at.replace(tzinfo=UTC))
            if not timestamp <= received_at <= available_at:
                raise ValueError("Quote times must be chronological: bar end, receipt, availability")
            latest.append(
                [
                    row["symbol"].upper(),
                    timestamp,
                    available_at,
                    row.get("open"),
                    row.get("high"),
                    row.get("low"),
                    row["close"],
                    row.get("volume"),
                    row.get("source"),
                    received_at,
                ]
            )
        if not latest:
            return
        with self._lock:
            self._conn.execute("BEGIN TRANSACTION")
            try:
                self._conn.execute(
                    """
                    INSERT INTO market_snapshots
                    WITH batch AS (
                        SELECT unnest(?) AS symbol, unnest(?) AS timestamp, unnest(?) AS available_at,
                            unnest(?) AS open, unnest(?) AS high, unnest(?) AS low, unnest(?) AS close,
                            unnest(?) AS volume, unnest(?) AS source, unnest(?) AS received_at
                    ), verified AS (
                        SELECT * FROM market_snapshots WHERE received_at IS NOT NULL
                    )
                    SELECT b.* FROM batch b ASOF LEFT JOIN verified v
                        ON b.symbol=v.symbol AND b.timestamp=v.timestamp AND b.available_at>=v.available_at
                    WHERE v.symbol IS NULL OR (b.open,b.high,b.low,b.close,b.volume,b.source)
                        IS DISTINCT FROM (v.open,v.high,v.low,v.close,v.volume,v.source)
                    ON CONFLICT DO NOTHING
                    """,
                    [list(column) for column in zip(*latest, strict=True)],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def put_snapshots(self, bars: Iterable[dict]) -> None:
        self.write_quotes(bars)

    def quote_bars(self, tickers: Iterable[str], start: datetime, end: datetime, *, as_of: datetime) -> list[dict]:
        tickers = sorted({ticker.upper() for ticker in tickers})
        if not tickers:
            return []
        return self._rows(
            """
            SELECT * FROM market_snapshots
            WHERE symbol IN (SELECT unnest(?)) AND timestamp BETWEEN ? AND ?
                AND received_at IS NOT NULL AND available_at <= ?
            QUALIFY row_number() OVER (
                PARTITION BY symbol, timestamp ORDER BY available_at DESC
            ) = 1
            ORDER BY timestamp, symbol
            """,
            [tickers, _db_time(start), _db_time(end), _db_time(as_of)],
        )

    def latest_quotes(self, tickers: Iterable[str], as_of: datetime | str | None = None) -> list[dict]:
        tickers = sorted({ticker.upper() for ticker in tickers})
        if not tickers:
            return []
        cutoff = _utc(as_of) if as_of is not None else datetime.now(UTC)
        return self._rows(
            """
            SELECT * FROM market_snapshots
            WHERE symbol IN (SELECT unnest(?)) AND timestamp <= ? AND available_at <= ? AND received_at IS NOT NULL
            QUALIFY row_number() OVER (
                PARTITION BY symbol ORDER BY timestamp DESC, available_at DESC
            ) = 1
            ORDER BY symbol
            """,
            [tickers, _db_time(cutoff), _db_time(cutoff)],
        )

    def write_event_study(
        self,
        event_id: str,
        ticker: str,
        car_1h: float | None = None,
        car_1d: float | None = None,
        car_5d: float | None = None,
        benchmark: str | None = None,
        methodology: str | None = None,
        *,
        tags: Iterable[str] | None = None,
        occurred_at: datetime | str,
        available_at: datetime | str | None = None,
        available_1h: datetime | str | None = None,
        available_1d: datetime | str | None = None,
        available_5d: datetime | str | None = None,
        coverage: dict[str, dict] | None = None,
    ) -> None:
        occurred_at = _utc(occurred_at)
        available_at = _utc(available_at) if available_at is not None else datetime.now(UTC)
        cars = (car_1h, car_1d, car_5d)
        observations = (available_1h, available_1d, available_5d)
        availability = [
            _utc(observed or available_at) if car is not None else None
            for car, observed in zip(cars, observations, strict=True)
        ]
        if any(observed is not None and observed < occurred_at for observed in availability):
            raise ValueError("CAR availability precedes the event")
        proofs = []
        for horizon, car, known in zip(_HORIZONS, cars, availability, strict=True):
            proof = (coverage or {}).get(horizon)
            if proof is None:
                proofs.append(None)
                continue
            baseline = _utc(proof["baseline_at"])
            exit_at = _utc(proof["exit_at"])
            received = _utc(proof["received_at"])
            count = proof["expected_bars"]
            if (
                known is None or not math.isfinite(car) or not proof.get("source") or not benchmark or not methodology
                or type(count) is not int or count < 2 or proof.get("missing_paired_bars") != 0
                or not baseline < occurred_at <= exit_at <= received <= known
            ):
                raise ValueError("Verified CAR requires complete paired coverage and acquisition provenance")
            proofs.append(_payload(
                {"baseline_at": baseline, "exit_at": exit_at, "received_at": received, "available_at": known,
                 "expected_bars": count, "source": proof["source"], "car": car, "methodology": methodology},
                ("baseline_at", "exit_at", "received_at", "available_at"),
            ))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO event_studies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO UPDATE SET
                    car_1h = coalesce(event_studies.car_1h, excluded.car_1h),
                    car_1d = coalesce(event_studies.car_1d, excluded.car_1d),
                    car_5d = coalesce(event_studies.car_5d, excluded.car_5d),
                    available_1h = coalesce(event_studies.available_1h, excluded.available_1h),
                    available_1d = coalesce(event_studies.available_1d, excluded.available_1d),
                    available_5d = coalesce(event_studies.available_5d, excluded.available_5d),
                    benchmark = coalesce(event_studies.benchmark, excluded.benchmark),
                    methodology = coalesce(event_studies.methodology, excluded.methodology),
                    tags = coalesce(event_studies.tags, excluded.tags),
                    verified_1h = coalesce(event_studies.verified_1h, excluded.verified_1h),
                    verified_1d = coalesce(event_studies.verified_1d, excluded.verified_1d),
                    verified_5d = coalesce(event_studies.verified_5d, excluded.verified_5d)
                """,
                [
                    event_id,
                    ticker.upper(),
                    _db_time(occurred_at),
                    *cars,
                    *(_db_time(observed) if observed is not None else None for observed in availability),
                    benchmark,
                    methodology,
                    sorted(set(tags)) if tags is not None else None,
                    *proofs,
                ],
            )

    def _available_studies(
        self,
        cutoff: datetime,
        extra_condition: str,
        params: list,
        limit: int | None = None,
    ) -> list[dict]:
        limit_clause = "LIMIT ?" if limit is not None else ""
        qualified = ", ".join(
            f"CASE WHEN (verified_{horizon}->>'available_at')::TIMESTAMP <= ? "
            f"THEN verified_{horizon} END AS known_{horizon}"
            for horizon in _HORIZONS
        )
        columns = ", ".join(
            f"(known_{horizon}->>'car')::DOUBLE AS car_{horizon}, "
            f"(known_{horizon}->>'available_at')::TIMESTAMP AS available_{horizon}"
            for horizon in _HORIZONS
        )
        return self._rows(
            f"""
            WITH known AS (
                SELECT event_id, ticker, occurred_at, benchmark, tags, {qualified}
                FROM event_studies
                WHERE occurred_at < ?
            )
            SELECT event_id, ticker, occurred_at, benchmark, tags, {columns},
                coalesce(known_1h->>'methodology', known_1d->>'methodology', known_5d->>'methodology') AS methodology
            FROM known
            WHERE (known_1h IS NOT NULL OR known_1d IS NOT NULL OR known_5d IS NOT NULL) AND ({extra_condition})
            ORDER BY occurred_at DESC, event_id, ticker
            {limit_clause}
            """,
            [*[_db_time(cutoff)] * 4, *params, *([limit] if limit is not None else [])],
        )

    def event_studies(self, event_ids: Iterable[str], as_of: datetime | str | None = None) -> list[dict]:
        event_ids = sorted(set(event_ids))
        if not event_ids:
            return []
        cutoff = _utc(as_of) if as_of is not None else datetime.now(UTC)
        return self._available_studies(cutoff, "event_id IN (SELECT unnest(?))", [event_ids])

    def historical_car(
        self,
        ticker: str,
        tags: Iterable[str] = (),
        limit: int = 30,
        as_of: datetime | str | None = None,
    ) -> list[dict]:
        cutoff = _utc(as_of) if as_of is not None else datetime.now(UTC)
        tags = sorted(set(tags))
        condition = "ticker = ? AND list_has_any(tags, ?)" if tags else "ticker = ?"
        params = [ticker.upper(), tags] if tags else [ticker.upper()]
        return self._available_studies(cutoff, condition, params, limit)

    def write_iv(
        self,
        ticker: str,
        timestamp: datetime | str,
        expiry: str,
        implied_volatility: float,
        source: str,
    ) -> None:
        if not 0 < implied_volatility < float("inf"):
            raise ValueError("Implied volatility must be finite and positive")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO iv_baselines VALUES (?, ?, ?, ?, ?)
                ON CONFLICT DO UPDATE SET implied_volatility = excluded.implied_volatility
                """,
                [ticker.upper(), _db_time(timestamp), expiry, implied_volatility, source],
            )

    def latest_iv(self, ticker: str, as_of: datetime | str | None = None) -> list[dict]:
        cutoff = _utc(as_of) if as_of is not None else datetime.now(UTC)
        return self._rows(
            """
            SELECT * FROM iv_baselines WHERE ticker = ? AND timestamp <= ? AND expiry >= CAST(? AS DATE)
            QUALIFY row_number() OVER (PARTITION BY expiry, source ORDER BY timestamp DESC) = 1
            ORDER BY expiry, source
            """,
            [ticker.upper(), _db_time(cutoff), cutoff.date()],
        )

    def put_paper_signal(self, signal: dict) -> None:
        signal_id = signal["signal_id"]
        with self._lock:
            existing = self._payload_rows(
                "SELECT payload FROM paper_signals WHERE signal_id = ?",
                [signal_id],
                _SIGNAL_DATES,
            )
            original = existing[0] if existing else {}
            merged = {**original, **signal}
            if original:
                for field in ("event_id", "ticker", "benchmark", "direction", "issued_at"):
                    if field in original:
                        merged[field] = original[field]
                for field in _ENTRY_KEYS:
                    if original.get(field) is not None:
                        merged[field] = original[field]
            issued = _utc(merged["issued_at"])
            merged["check_after"] = _utc(merged.get("check_after") or issued)
            merged["done"] = bool(original.get("done") or merged.get("done"))
            payload = _payload(merged, _SIGNAL_DATES)
            if original:
                # Observations reference the immutable ID, independent of schedule rewrites.
                self._conn.execute(
                    "UPDATE paper_signals SET check_after = ?, done = ?, payload = ? WHERE signal_id = ?",
                    [_db_time(merged["check_after"]), merged["done"], payload, signal_id],
                )
            else:
                self._conn.execute("BEGIN TRANSACTION")
                try:
                    self._conn.execute("INSERT INTO paper_signal_ids VALUES (?)", [signal_id])
                    self._conn.execute(
                        "INSERT INTO paper_signals VALUES (?, ?, ?, ?, ?, ?)",
                        [
                            signal_id,
                            merged["ticker"],
                            _db_time(issued),
                            _db_time(merged["check_after"]),
                            merged["done"],
                            payload,
                        ],
                    )
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise

    def get_paper_signal(self, signal_id: str) -> dict | None:
        rows = self._payload_rows(
            "SELECT payload FROM paper_signals WHERE signal_id = ?",
            [signal_id],
            _SIGNAL_DATES,
        )
        return rows[0] if rows else None

    def put_paper_observation(self, observation: dict) -> None:
        horizon = observation["horizon"]
        if horizon not in _HORIZONS:
            raise ValueError(f"Unsupported paper horizon: {horizon}")
        with self._lock:
            self._conn.execute(
                "INSERT INTO paper_observations VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                [
                    observation["signal_id"],
                    horizon,
                    _db_time(observation["observed_at"]),
                    _payload(observation, _OBSERVATION_DATES),
                ],
            )

    def list_paper_signals(self, limit: int | None = None) -> list[dict]:
        sql = "SELECT payload FROM paper_signals ORDER BY issued_at DESC, signal_id"
        return self._payload_rows(
            sql + (" LIMIT ?" if limit is not None else ""),
            [limit] if limit is not None else [],
            _SIGNAL_DATES,
        )

    def list_paper_observations(self, limit: int | None = None) -> list[dict]:
        sql = "SELECT payload FROM paper_observations ORDER BY observed_at DESC, signal_id, horizon"
        return self._payload_rows(
            sql + (" LIMIT ?" if limit is not None else ""),
            [limit] if limit is not None else [],
            _OBSERVATION_DATES,
        )

    def graph_pulse_metrics(self, as_of: datetime, since: datetime) -> tuple[int, float | None]:
        cutoff = _db_time(as_of)
        metrics = self._rows("""
            WITH marks AS (
                SELECT try_cast(json_extract(o.payload, '$.gross_return') AS DOUBLE) AS gross_return
                FROM paper_observations o JOIN paper_signals s USING (signal_id)
                WHERE o.observed_at BETWEEN ? AND ? AND json_extract_string(s.payload, '$.horizon') = o.horizon
            )
            SELECT (SELECT count(*) FROM paper_signals WHERE NOT done AND issued_at <= ?) AS pending,
                   avg(CASE WHEN gross_return > 0 THEN 100.0 ELSE 0.0 END) AS win_rate
            FROM marks WHERE isfinite(gross_return)
        """, [_db_time(since), cutoff, cutoff])[0]
        return metrics["pending"], metrics["win_rate"]

    def list_pending_paper(self, now: datetime | str, limit: int = 100) -> list[dict]:
        rows = self._rows(
            """
            SELECT s.payload, list(o.horizon ORDER BY o.horizon) FILTER (o.horizon IS NOT NULL) AS completed
            FROM paper_signals s LEFT JOIN paper_observations o USING (signal_id)
            WHERE s.issued_at <= ? AND s.check_after <= ? AND NOT s.done
            GROUP BY s.signal_id, s.payload, s.check_after, s.issued_at
            HAVING count(o.horizon) < 3
            ORDER BY s.check_after, s.issued_at, s.signal_id
            LIMIT ?
            """,
            [_db_time(now), _db_time(now), limit],
        )
        return [
            {**_load_payload(row["payload"], _SIGNAL_DATES), "completed_horizons": row["completed"] or []}
            for row in rows
        ]

    def put_study_job(self, job: dict, *, insert_only: bool = False) -> None:
        on_conflict = (
            "ON CONFLICT DO NOTHING"
            if insert_only
            else """
            ON CONFLICT DO UPDATE SET check_after = excluded.check_after, done = excluded.done,
                payload = excluded.payload
            WHERE NOT study_jobs.done
        """
        )
        with self._lock:
            self._conn.execute(
                f"INSERT INTO study_jobs VALUES (?, ?, ?, ?, ?, ?) {on_conflict}",
                [
                    job["event_id"],
                    job["ticker"],
                    _db_time(job["occurred_at"]),
                    _db_time(job["check_after"]),
                    bool(job.get("done")),
                    _payload(job, _JOB_DATES),
                ],
            )

    def list_study_jobs(self, now: datetime | str, limit: int = 100) -> list[dict]:
        return self._payload_rows(
            """
            SELECT payload FROM study_jobs WHERE check_after <= ? AND NOT done
            ORDER BY check_after, occurred_at, event_id, ticker
            LIMIT ?
            """,
            [_db_time(now), limit],
            _JOB_DATES,
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
