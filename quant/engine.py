from __future__ import annotations

import asyncio
import hashlib
import logging
import math
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from .analytics import accumulated_abnormal_return, car_summary, chase_flags, performance, snapshot
from .calendar import HORIZONS, SessionClock, utc
from .market import BAR_SIZE, Bar, MarketData, MarketDataUnavailable
from .quotes import QuoteSource

if TYPE_CHECKING:
    from common.models import Strategy
    from storage.market import MarketStore


LOGGER = logging.getLogger(__name__)
RETRY = timedelta(minutes=15)
EXIT_GRACE = timedelta(days=2)
STUDY_METHODOLOGY = "sum of target-minus-benchmark returns over every expected XNYS 5m bar from a pre-event close"


class QuantEngine:
    def __init__(
        self,
        market: MarketData,
        store: MarketStore,
        benchmark: str = "SPY",
        *,
        chase_15m_pct: float = 2.0,
        chase_day_pct: float = 4.0,
        chase_volume_ratio: float = 2.0,
        clock: SessionClock | None = None,
        batch_size: int = 16,
        quote_source: QuoteSource | None = None,
        receipt_clock: Callable[[], datetime] | None = None,
    ):
        self.market = market
        self.store = store
        self.benchmark = benchmark
        self.chase_thresholds = (chase_15m_pct, chase_day_pct, chase_volume_ratio)
        self.clock = clock or SessionClock()
        self.batch_size = batch_size
        self.quote_source = quote_source
        self._now = receipt_clock or (lambda: datetime.now(UTC))
        self.study_observer: Callable[[dict, dict[str, tuple[datetime, float]], datetime], Awaitable[None]] | None = None
        self._observe_lock = asyncio.Lock()

    @property
    def source(self) -> str:
        return getattr(self.market, "source_name", type(self.market).__name__)

    async def _bars(
        self, symbols: Sequence[str], start: datetime, end: datetime, *, extended: bool = False,
        as_of: datetime | None = None,
    ) -> tuple[list[Bar], datetime]:
        if start > end or not symbols:
            return [], as_of or utc(self._now())
        try:
            rows = await self.market.bars(symbols, start, end, extended=extended)
        except MarketDataUnavailable as exc:
            LOGGER.warning("Market prices unavailable from %s: %s", self.source, exc)
            rows = []
        received = utc(self._now())
        clean = {}
        for bar in rows:
            timestamp = utc(bar["timestamp"])
            if (
                start <= timestamp <= min(end, received)
                and bar["symbol"] in symbols
                and math.isfinite(bar["close"])
                and bar["close"] > 0
            ):
                clean[bar["symbol"], timestamp] = {
                    **bar, "timestamp": timestamp, "received_at": received, "available_at": received,
                    "source": self.source,
                }
        self.store.write_quotes(clean.values())
        cutoff = utc(as_of or received)
        return self.store.quote_bars(symbols, start, end, as_of=cutoff), cutoff

    async def _quotes(self, symbols: Sequence[str], now: datetime) -> dict[str, dict]:
        if self.quote_source is None:
            return {}
        try:
            return await self.quote_source.best_quotes(symbols, now)
        except MarketDataUnavailable as exc:
            LOGGER.warning("Best bid/offer unavailable: %s", exc)
            return {}

    async def market_context(
        self, symbols: Iterable[str], *, as_of: datetime | None = None, include_book: bool = True
    ) -> dict[str, dict]:
        now = utc(as_of or self._now())
        symbols = tuple(dict.fromkeys(symbols))
        if not symbols:
            return {}
        by_symbol: dict[str, list[Bar]] = {symbol: [] for symbol in symbols}
        window = self._bars(symbols, now - timedelta(days=14), now, extended=True, as_of=as_of)
        if include_book and self.quote_source is not None:
            (rows, cutoff), book = await asyncio.gather(window, self._quotes(symbols, now))
        else:
            (rows, cutoff), book = await window, {}
        for row in rows:
            by_symbol[row["symbol"]].append(row)
        prior_close = self.clock.previous_close(now)
        result = {
            symbol: {"source": self.source, **snapshot(rows, prior_close, cutoff)}
            for symbol, rows in by_symbol.items()
        }
        for symbol, best_offer in book.items():
            if symbol in result:
                result[symbol]["best_bid_offer"] = best_offer
        return result

    async def record(
        self,
        event_id: str,
        strategy: Strategy,
        *,
        as_of: datetime | None = None,
        similar_event_ids: Iterable[str] = (),
    ) -> dict:
        now = utc(as_of or self._now())
        analog_ids = [key for key in dict.fromkeys(similar_event_ids) if key != event_id]
        records = []
        for trade in strategy.trades:
            identifier = hashlib.sha256(
                f"{event_id}\0{trade.ticker}\0{trade.direction}\0{trade.horizon}".encode()
            ).hexdigest()
            existing = self.store.get_paper_signal(identifier)
            if existing is not None:
                records.append(existing)
                continue
            signal = {
                "signal_id": identifier,
                "event_id": event_id,
                "ticker": trade.ticker,
                "benchmark": self.benchmark,
                "direction": trade.direction,
                "horizon": trade.horizon,
                "issued_at": now,
                "check_after": self.clock.next_entry(now),
                "details": trade.model_dump(mode="json"),
            }
            self.store.put_paper_signal(signal)
            records.append(signal)

        pending_at = {utc(signal["issued_at"]) for signal in records if "checks" not in signal}
        market = {
            at: await self.market_context(
                (
                    signal["ticker"]
                    for signal in records
                    if utc(signal["issued_at"]) == at and "checks" not in signal
                ),
                as_of=at,
                include_book=False,
            )
            for at in sorted(pending_at)
        }
        studies = {
            at: self.store.event_studies(analog_ids, as_of=at) if analog_ids else [] for at in pending_at
        }
        checks = []
        for signal in records:
            if "checks" in signal:
                checks.append(signal["checks"])
                continue
            ticker = signal["ticker"]
            direction = signal["direction"]
            issued_at = utc(signal["issued_at"])
            quote = market[issued_at][ticker]
            flags = chase_flags(quote, direction, *self.chase_thresholds)
            comparable = (row for row in studies[issued_at] if row["ticker"] == ticker)
            check = {
                "signal_id": signal["signal_id"],
                "ticker": ticker,
                "direction": direction,
                "horizon": signal["horizon"],
                "flags": flags,
                "quote": quote,
                "historical_car": car_summary(comparable, direction),
            }
            self.store.put_paper_signal({"signal_id": signal["signal_id"], "checks": check})
            checks.append(check)
        return {"signals": checks, "flags": sorted({flag for check in checks for flag in check["flags"]})}

    async def _pairs(
        self, ticker: str, benchmark: str, start: datetime, end: datetime
    ) -> tuple[dict[datetime, tuple[float, float]], datetime]:
        symbols = tuple(dict.fromkeys((ticker, benchmark)))
        rows, received = await self._bars(symbols, start, end)
        grouped: dict[str, dict[datetime, float]] = {symbol: {} for symbol in symbols}
        for row in rows:
            stamp = row["timestamp"]
            if self.clock.is_regular_bar(stamp):
                grouped[row["symbol"]][stamp] = row["close"]
        target, broad_market = grouped[ticker], grouped[benchmark]
        return {
            stamp: (target[stamp], broad_market[stamp])
            for stamp in sorted(target.keys() & broad_market.keys())
        }, received

    @staticmethod
    def _exit(pairs: dict[datetime, tuple[float, float]], due: datetime) -> datetime | None:
        return next((stamp for stamp in pairs if due <= stamp <= due + BAR_SIZE), None)

    async def _observe_signal(self, signal: dict, now: datetime) -> int:
        signal_id = signal["signal_id"]
        ticker, benchmark = signal["ticker"], signal["benchmark"]
        if signal.get("entry_price") is None:
            expected_entry = self.clock.next_entry(utc(signal["issued_at"]))
            if expected_entry > now:
                self.store.put_paper_signal({**signal, "check_after": expected_entry})
                return 0
            entry_deadline = self.clock.due_times(expected_entry, completed_bar=True)["1d"]
            pairs, received = await self._pairs(ticker, benchmark, expected_entry, min(now, entry_deadline))
            if not pairs:
                expired = now > entry_deadline + EXIT_GRACE
                self.store.put_paper_signal(
                    {
                        **signal,
                        "status": "entry_unavailable" if expired else "awaiting_entry",
                        "check_after": now + RETRY,
                        "done": expired,
                    }
                )
                return 0
            entry_at, (entry_price, entry_benchmark) = next(iter(pairs.items()))
            due = self.clock.due_times(entry_at, completed_bar=True)
            signal = {
                **signal,
                "entry_at": entry_at,
                "entry_observed_at": max(now, received).isoformat(),
                "entry_price": entry_price,
                "entry_benchmark": entry_benchmark,
                "status": "tracking",
                "check_after": min(due.values()),
                **{f"due_{horizon}": timestamp for horizon, timestamp in due.items()},
            }
            self.store.put_paper_signal(signal)

        due = {horizon: utc(signal[f"due_{horizon}"]) for horizon in HORIZONS}
        expired = set(signal.get("expired_horizons", []))
        completed = set(signal.get("completed_horizons", []))
        ready = {
            key: timestamp
            for key, timestamp in due.items()
            if key not in completed | expired and timestamp <= now
        }
        if ready:
            pairs, received = await self._pairs(
                ticker, benchmark, min(ready.values()), min(now, max(ready.values()) + BAR_SIZE)
            )
        sign = 1 if signal["direction"] == "long" else -1
        written = 0
        for horizon, timestamp in ready.items():
            observed_at = self._exit(pairs, timestamp)
            if observed_at is None:
                if now > timestamp + EXIT_GRACE:
                    expired.add(horizon)
                continue
            exit_price, benchmark_price = pairs[observed_at]
            asset_return = exit_price / signal["entry_price"] - 1
            benchmark_return = benchmark_price / signal["entry_benchmark"] - 1
            self.store.put_paper_observation(
                {
                    "signal_id": signal_id,
                    "horizon": horizon,
                    "due_at": timestamp,
                    "observed_at": observed_at,
                    "backfilled_at": max(now, received).isoformat(),
                    "exit_price": exit_price,
                    "benchmark_price": benchmark_price,
                    "gross_return": sign * asset_return,
                    "abnormal_return": sign * (asset_return - benchmark_return),
                    "source": self.source,
                }
            )
            written += 1
            completed.add(horizon)

        remaining = set(HORIZONS) - completed - expired
        next_check = min((max(due[key], now + RETRY) for key in remaining), default=now)
        state = "tracking" if remaining else "complete_with_gaps" if expired else "complete"
        self.store.put_paper_signal(
            {
                **signal,
                "expired_horizons": sorted(expired),
                "check_after": next_check,
                "status": state,
                "done": not remaining,
            }
        )
        return written

    async def schedule_event_study(
        self, event_id: str, tickers: Iterable[str], occurred_at: datetime, *, tags: Iterable[str] = ()
    ) -> None:
        occurred_at = utc(occurred_at)
        tags = tuple(dict.fromkeys(tags))
        due = {key: self._study_end(value) for key, value in self.clock.due_times(occurred_at).items()}
        baseline_at = self.clock.pre_event_bar(occurred_at)
        for ticker in dict.fromkeys(tickers):
            self.store.put_study_job(
                {
                    "event_id": event_id,
                    "ticker": ticker,
                    "benchmark": self.benchmark,
                    "occurred_at": occurred_at,
                    "check_after": due["1h"],
                    "baseline_at": baseline_at.isoformat(),
                    "tags": list(tags),
                    "due": {key: timestamp.isoformat() for key, timestamp in due.items()},
                    "done": False,
                },
                insert_only=True,
            )

    def _study_end(self, timestamp: datetime) -> datetime:
        return timestamp if self.clock.is_regular_bar(timestamp) else self.clock.next_entry(timestamp)

    async def _observe_study(self, job: dict, now: datetime) -> None:
        done_horizons = set(job.get("done_horizons", []))
        expired_horizons = set(job.get("expired_horizons", []))
        due = {key: self._study_end(utc(value)) for key, value in job["due"].items()}
        ready = {key: value for key, value in due.items() if key not in done_horizons | expired_horizons and value <= now}
        if not ready:
            return
        baseline = utc(job["baseline_at"])
        pairs, received = await self._pairs(
            job["ticker"], job["benchmark"], baseline, max(ready.values())
        )
        computed_at = max(now, received)
        coverage = job.get("coverage", {}).copy()
        proofs = {}
        results = {}
        observed = {}
        for horizon, timestamp in ready.items():
            expected = self.clock.regular_bar_times(baseline, timestamp)
            missing = [stamp for stamp in expected if stamp not in pairs]
            complete = len(expected) >= 2 and expected[0] == baseline and expected[-1] == timestamp and not missing
            coverage[horizon] = {"expected_bars": len(expected), "missing_paired_bars": len(missing),
                                 "status": "complete" if complete else "incomplete"}
            if complete:
                car = accumulated_abnormal_return([pairs[stamp] for stamp in expected])
                if not math.isfinite(car):
                    continue
                results[f"car_{horizon}"] = car
                results[f"available_{horizon}"] = computed_at
                proofs[horizon] = {**coverage[horizon], "baseline_at": baseline, "exit_at": timestamp,
                                   "received_at": received, "source": self.source}
                observed[horizon] = (timestamp, car)
                done_horizons.add(horizon)
            elif now > timestamp + EXIT_GRACE:
                expired_horizons.add(horizon)
        if results:
            self.store.write_event_study(
                job["event_id"],
                job["ticker"],
                benchmark=job["benchmark"],
                methodology=f"{STUDY_METHODOLOGY}; source: {self.source}",
                tags=job["tags"],
                occurred_at=job["occurred_at"],
                available_at=computed_at,
                coverage=proofs,
                **results,
            )
            if self.study_observer is not None:
                await self.study_observer(job, observed, computed_at)
        remaining = set(HORIZONS) - done_horizons - expired_horizons
        check_after = min((max(due[key], now + RETRY) for key in remaining), default=now)
        self.store.put_study_job(
            {
                **job,
                "check_after": check_after,
                "done": not remaining,
                "done_horizons": sorted(done_horizons),
                "expired_horizons": sorted(expired_horizons),
                "coverage": coverage,
            }
        )

    async def observe_due(self, *, now: datetime | None = None) -> int:
        now = utc(now or self._now())
        async with self._observe_lock:
            written = 0
            for signal in self.store.list_pending_paper(now, limit=self.batch_size):
                written += await self._observe_signal(signal, now)
            for job in self.store.list_study_jobs(now, limit=self.batch_size):
                await self._observe_study(job, now)
            return written

    def performance(self) -> dict:
        signals = self.store.list_paper_signals()
        by_signal = {signal["signal_id"]: signal for signal in signals}
        observations = self.store.list_paper_observations()
        return {
            "signals": len(signals),
            "pending_signals": sum(not signal.get("done", False) for signal in signals),
            "observations": len(observations),
            "by_horizon": {
                horizon: performance(row for row in observations if row["horizon"] == horizon)
                for horizon in HORIZONS
            },
            "proposed_horizon": performance(
                row for row in observations if row["horizon"] == by_signal[row["signal_id"]].get("horizon")
            ),
        }
