from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from portfolio.actions import CorporateActions
from portfolio.broker import AssetCapabilities
from portfolio.fx import FRANKFURT, FXRate
from portfolio.quotes import EPOCH, Quote
from portfolio.replay import (
    REPLAY_CONFIG_FIELDS,
    Fixture,
    RecordedAssets,
    RecordedFeed,
    ReplayClock,
    ReplaySettings,
    execution_config,
    execution_config_hash,
)
from portfolio.types import ACTIVE_STATUSES
from quant.calendar import EASTERN, SessionClock, utc
from research.validation import MODES

REPLAY_MODES = MODES - {"forward_paper"}
ACTION_KINDS = {"forward_splits", "reverse_splits", "cash_dividends"}
BENCHMARKS = ("SPY", "QQQ")


@dataclass
class ReplayFrame:
    quotes: list[Quote] = field(default_factory=list)
    events: list[tuple[str, str]] = field(default_factory=list)
    fx: list[FXRate] = field(default_factory=list)
    assets: dict[str, AssetCapabilities] = field(default_factory=dict)
    actions: list[tuple[str, dict]] = field(default_factory=list)


def _quote(record: dict) -> tuple[datetime, Quote]:
    market_at = utc(record["timestamp"])
    if record.get("received_at") is None:
        raise ValueError("Replay requires a recorded quote receipt time")
    received = utc(record["received_at"])
    available = utc(record.get("available_at") or received)
    if not market_at <= received <= available:
        raise ValueError("Misordered quote times")
    if type(record["realtime"]) is not bool:
        raise ValueError("Quote realtime must be a boolean")
    bid, ask = float(record["bid"]), float(record["ask"])
    bid_size, ask_size = int(record["bid_size"]), int(record["ask_size"])
    if not all(math.isfinite(value) and value >= 0 for value in (bid, ask)) or min(bid_size, ask_size) < 0:
        raise ValueError("Invalid quote value")
    elapsed = market_at - EPOCH
    microseconds = (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds
    nanoseconds = int(record.get("timestamp_ns") or microseconds * 1000)
    if nanoseconds // 1000 != microseconds:
        raise ValueError("Quote nanosecond timestamp disagrees with event time")
    return available, Quote(
        ticker=record["ticker"],
        timestamp=market_at,
        received_at=received,
        bid=bid,
        ask=ask,
        source=record["source"],
        feed=record["feed"],
        realtime=record["realtime"],
        connection=int(record.get("connection", 1)),
        ask_size=ask_size,
        bid_size=bid_size,
        conditions=tuple(record.get("conditions", ())),
        provider_time=record.get("provider_time", ""),
        timestamp_ns=nanoseconds,
    )


def _fx(record: dict) -> FXRate:
    available = utc(record["available_at"])
    observed = utc(record["observed_at"])
    received = utc(record["received_at"]) if record.get("received_at") else available
    rate = Decimal(record["rate"])
    if not observed <= received <= available or not rate.is_finite() or rate <= 0:
        raise ValueError("Invalid FX input chronology or value")
    observed_date = (
        date.fromisoformat(record["observed_date"]) if record.get("observed_date") else observed.date()
    )
    return FXRate(observed, rate, record["url"], record["source"], observed_date, available)


def _fx_expiry(value: FXRate) -> datetime:
    # FXProvider accepts an ECB daily observation through the fifth following Frankfurt date.
    return utc(datetime.combine(value.observed_date + timedelta(days=6), time.min, FRANKFURT))


def _action(record: dict) -> tuple[datetime, str, dict]:
    known = utc(record["available_at"])
    receipt = utc(record["received_at"]) if record.get("received_at") else known
    release = utc(record["published_at"]) if record.get("published_at") else receipt
    kind = record["kind"]
    payload = record["payload"]
    if not release <= receipt <= known or kind not in ACTION_KINDS or not record.get("source"):
        raise ValueError("Invalid corporate action availability or provenance")
    if not payload.get("id") or not payload.get("symbol"):
        raise ValueError("Corporate action requires an identifier and symbol")
    ex = utc(datetime.combine(date.fromisoformat(payload["ex_date"]), time.min, EASTERN))
    effective = ex
    if kind == "cash_dividends":
        pay = utc(datetime.combine(date.fromisoformat(payload["payable_date"]), time.min, EASTERN))
        effective = max(ex, pay)
    return max(known, effective), kind, payload


def _populate(payload: dict) -> dict[datetime, ReplayFrame]:
    frames: dict[datetime, ReplayFrame] = defaultdict(ReplayFrame)
    for asset in payload.get("assets", []):
        available = utc(asset["available_at"])
        flags = asset["capabilities"]
        if (
            not asset["source"]
            or not asset["data_version"]
            or not all(
                type(flags[key]) is bool
                for key in ("tradable", "marginable", "shortable", "easy_to_borrow", "fractionable")
            )
        ):
            raise ValueError("Historical asset capabilities require declared provenance and boolean flags")
        capability = AssetCapabilities(**flags)
        group = frames[available].assets
        previous = group.get(asset["ticker"])
        if previous is not None and previous != capability:
            raise ValueError("Conflicting asset capabilities at one availability timestamp")
        group[asset["ticker"]] = capability
    quote_revisions = {}
    for record in payload["quotes"]:
        available, quote = _quote(record)
        key = (available, quote.ticker, quote.source, quote.feed, quote.timestamp_ns, quote.received_at)
        prior = quote_revisions.get(key)
        if prior is not None and prior != quote:
            raise ValueError("Conflicting quote revisions at one availability timestamp")
        if prior is None:
            frames[available].quotes.append(quote)
            quote_revisions[key] = quote
    for event in payload["events"]:
        at = utc(event["available_at"])
        if utc(event["payload"]["execution_event"]["inferred_at"]) > at:
            raise ValueError("Event inference unavailable when replay scheduled")
        body = json.dumps(event["payload"], sort_keys=True, allow_nan=False, default=str)
        frames[at].events.append((event["event_id"], body))
    for record in payload["fx"]:
        fx = _fx(record)
        frames[fx.fetched_at].fx.append(fx)
    unique_actions = {}
    for record in payload.get("corporate_actions", []):
        available = utc(record["available_at"])
        at, kind, action = _action(record)
        key = (kind, action["id"])
        if key in unique_actions and unique_actions[key] != (at, action):
            raise ValueError("Ambiguous corporate action revision")
        if key not in unique_actions:
            unique_actions[key] = (at, action)
            frames[at].actions.append((kind, action))
        # An early announcement counts as an input; an effective time alone does not extend a replay.
        frames[available]
    return frames


def _apply_actions(service, pending: list[tuple[str, dict]], *, now: datetime) -> list[tuple[str, dict]]:
    waiting = []
    for kind, action in pending:
        symbol = action["symbol"]
        deferred = False
        for account in service.ledger.accounts():
            if account.kind in {"paper", "cash"}:
                continue
            if not any(fill.symbol == symbol for fill in service.ledger.fills(account.account_id)):
                continue
            if kind != "cash_dividends" and any(
                order.symbol == symbol for order in service.ledger.orders(account.account_id, ACTIVE_STATUSES)
            ):
                deferred = True
                continue
            CorporateActions.apply(service.ledger, account, kind, action, now)
        if deferred:
            waiting.append((kind, action))
    return waiting


class BenchmarkCoverage:
    """Measure observed BBO coverage without creating synthetic benchmark prices."""

    def __init__(self, clock: ReplayClock, settings: ReplaySettings):
        self.feed = settings.portfolio_feed
        self.max_age = timedelta(seconds=settings.portfolio_max_quote_age_seconds)
        self.anchors = {}
        self.rows = {ticker: [] for ticker in BENCHMARKS}
        self.known = {ticker: 0 for ticker in BENCHMARKS}
        self.executable = self.known.copy()
        sessions = SessionClock()
        start = clock.start.astimezone(EASTERN).date().isoformat()
        end = clock.end.astimezone(EASTERN).date().isoformat()
        for session in sessions.calendar.sessions_in_range(start, end):
            opening, closing = sessions._bounds(session)
            for label, start, cutoff in (("open", opening, opening + self.max_age),
                                         ("close", closing - self.max_age, closing)):
                if clock.start <= (opening if label == "open" else closing) and cutoff <= clock.end:
                    self.anchors[cutoff] = (session.date().isoformat(), label, start)
                    clock.schedule(cutoff)

    def observe(self, quote: Quote, now: datetime) -> None:
        if quote.ticker in self.known and quote.feed == self.feed and quote.source == "alpaca_ws":
            self.known[quote.ticker] += 1
            if quote.fillable(now, self.max_age):
                self.executable[quote.ticker] += 1

    def sample(self, feed: RecordedFeed, now: datetime) -> None:
        if now not in self.anchors:
            return
        session, label, start = self.anchors[now]
        for ticker in self.rows:
            quote = feed.fillable(ticker, now, self.max_age)
            self.rows[ticker].append({
                "session": session, "anchor": label, "cutoff": now,
                "quote_at": quote.timestamp if quote is not None and quote.timestamp >= start else None,
            })

    def report(self, mode: str) -> dict:
        result = {}
        for ticker, rows in self.rows.items():
            missing = sum(row["quote_at"] is None for row in rows)
            status = (
                "missing_executable_bbo" if not self.executable[ticker]
                else "partial_session_coverage" if missing
                else "observed_session_anchors" if rows
                else "observed_intraday_only"
            )
            result[ticker] = {
                "status": status, "websocket_revisions": self.known[ticker],
                "fresh_on_availability": self.executable[ticker], "anchors": rows,
            }
        return {
            "source": "recorded_websocket_bbo", "feed": self.feed, "benchmarks": result,
            "receipt_provenance": "synthetic_fixture" if mode == "offline_fixture" else "declared_historical_receipts",
        }


async def portfolio_replay(
    payload: dict,
    *,
    slippage_bps: Decimal | None = None,
    latency_ms: int | None = None,
    block_chase_risk: bool | None = None,
) -> dict:
    mode = payload["mode"]
    if mode not in REPLAY_MODES or not payload.get("data_version"):
        raise ValueError("Replay requires explicit historical or fixture provenance and a dataset version")
    requested_config = payload.get("execution_config", {})
    if not isinstance(requested_config, dict) or requested_config.keys() - REPLAY_CONFIG_FIELDS:
        raise ValueError("Replay execution_config only accepts portfolio execution settings")
    config = dict(requested_config)
    for key, override in (
        ("portfolio_slippage_bps", slippage_bps),
        ("portfolio_execution_delay_ms", latency_ms),
        ("portfolio_block_chase_risk", block_chase_risk),
    ):
        if override is not None:
            config[key] = override
    frames = _populate(payload)
    if not frames or not payload["fx"]:
        raise ValueError("Replay requires observations and a historical FX reference")

    action_availability = {utc(row["available_at"]) for row in payload.get("corporate_actions", [])}
    last_observed = max(
        at
        for at, frame in frames.items()
        if frame.quotes or frame.events or frame.fx or frame.assets or at in action_availability
    )
    end = utc(payload["end_at"]) if payload.get("end_at") else last_observed
    assets = RecordedAssets(fixture=mode == "offline_fixture")
    with TemporaryDirectory(prefix="alpha-validation-") as work:
        settings = ReplaySettings(data_dir=Path(work), **config)
        effective = execution_config(settings)
        feed = RecordedFeed(feed=settings.portfolio_feed)
        clock = ReplayClock(min(frames), end, settings=settings)
        coverage = BenchmarkCoverage(clock, settings)
        for at in frames:
            clock.schedule(at)
        service = Fixture(Path(work), settings, feed, None, assets).start()
        fx: FXRate | None = None
        pending_actions = []
        count = 0
        try:
            for now in clock:
                count += 1
                row = frames.get(now)
                if row is not None:
                    assets.current.update(row.assets)
                    if row.fx:
                        known = [*row.fx, *([fx] if fx is not None else [])]
                        fx = max(
                            known, key=lambda item: (item.timestamp, item.fetched_at, item.source, item.rate)
                        )
                        clock.schedule(_fx_expiry(fx))
                    for quote in sorted(
                        row.quotes,
                        key=lambda item: (item.timestamp, item.timestamp_ns, item.received_at, item.ticker),
                    ):
                        feed.observe(quote, now)
                        coverage.observe(quote, now)
                        clock.schedule(quote.timestamp + service.quote_max_age + datetime.resolution)
                    for event_id, body in sorted(row.events):
                        service.journal.accept(event_id, body, now)
                        clock.schedule(now + service.event_max_age + datetime.resolution)
                    pending_actions.extend(
                        sorted(row.actions, key=lambda item: (item[1]["ex_date"], item[0], item[1]["id"]))
                    )
                service.fx = fx if fx is not None and now < _fx_expiry(fx) else None
                coverage.sample(feed, now)
                if pending_actions:
                    pending_actions = _apply_actions(service, pending_actions, now=now)
                await service.step(now)
                if pending_actions:
                    pending_actions = _apply_actions(service, pending_actions, now=now)
                clock.order_deadlines(service)
            report = service.dashboard(end)
        finally:
            service.ledger.close()
            service.journal.close()
    return {
        "mode": mode,
        "data_version": payload["data_version"],
        "modern_llm_knowledge": mode == "historical_modern_llm",
        "execution_latency_ms": settings.portfolio_execution_delay_ms,
        "slippage_bps": settings.portfolio_slippage_bps,
        "block_chase_risk": settings.portfolio_block_chase_risk,
        "execution_config": effective,
        "execution_config_sha256": execution_config_hash(effective),
        "market_coverage": coverage.report(mode),
        "as_of": end,
        "clock_steps": count,
        "report": report,
    }
