from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from heapq import heappop, heappush
from pathlib import Path
from tempfile import TemporaryDirectory

from app.dry_run import run_dry_run
from common.config import Settings
from portfolio.broker import AssetCapabilities, ShadowBroker
from portfolio.engine import PortfolioEngine
from portfolio.fx import FXRate
from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger
from portfolio.quotes import Quote
from portfolio.service import PortfolioService, scenario_risk, scenarios
from portfolio.types import ACTIVE_STATUSES
from quant.calendar import SessionClock, utc

START = datetime(2025, 4, 4, 15, 18, tzinfo=UTC)

REPLAY_CONFIG_FIELDS = frozenset({
    "portfolio_mode", "portfolio_feed", "portfolio_synthetic_enabled", "portfolio_max_quote_age_seconds",
    "portfolio_max_event_age_seconds", "portfolio_intraday_leverage", "portfolio_overnight_leverage",
    "portfolio_leverage_enabled", "portfolio_allow_shorts", "portfolio_allow_fractional", "portfolio_block_chase_risk",
    "portfolio_close_assessment_minutes", "portfolio_close_restrict_minutes", "portfolio_close_reduce_minutes",
    "portfolio_maintenance_buffer", "portfolio_max_positions", "portfolio_min_cash_fraction",
    "portfolio_trailing_stop_fraction", "portfolio_benchmark_circuit_fraction", "portfolio_benchmark_window_seconds",
    "portfolio_max_spread_fraction", "portfolio_symbol_initial_margin", "portfolio_symbol_maintenance_margin",
    "portfolio_symbol_limit", "portfolio_sector_limit", "portfolio_maintenance_ratio", "portfolio_drawdown_limit",
    "portfolio_risk_warning_drawdown", "portfolio_recovery_max_gross", "portfolio_recovery_loss_limit",
    "portfolio_surprise_enabled", "portfolio_surprise_exploration_enabled", "portfolio_adaptive_fixed_enabled",
    "portfolio_cash_cny_enabled", "portfolio_daily_levered_spy_enabled", "portfolio_max_order_quantity",
    "portfolio_base_size", "portfolio_slippage_bps", "portfolio_commission_per_share", "portfolio_margin_apr",
    "portfolio_borrow_apr", "portfolio_intraday_financing", "portfolio_margin_apr_tiers",
    "portfolio_symbol_borrow_apr", "portfolio_execution_delay_ms",
})


class ReplaySettings(Settings):
    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        return (init_settings,)


def execution_config(settings: Settings) -> dict:
    """Export live/replay execution settings without secrets, paths or remote broker options."""
    return settings.model_dump(mode="json", include=REPLAY_CONFIG_FIELDS)


def execution_config_hash(config: dict) -> str:
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


class ReplayClock:
    """Advance a replay to observed input or due execution timers without inventing market ticks."""

    def __init__(self, start: datetime, end: datetime, *, settings: Settings):
        self.start, self.end = utc(start), utc(end)
        self.now: datetime | None = None
        self._pending: list[datetime] = []
        self._queued: set[datetime] = set()
        offsets = tuple(
            getattr(settings, f"portfolio_close_{phase}_minutes")
            for phase in ("assessment", "restrict", "reduce")
        )
        for at in (
            self.start,
            self.end,
            *SessionClock().replay_boundaries(self.start, self.end, close_offsets=offsets),
        ):
            self.schedule(at)

    def schedule(self, at: datetime | None) -> None:
        if (
            at is not None
            and self.start <= at <= self.end
            and (self.now is None or at > self.now)
            and at not in self._queued
        ):
            heappush(self._pending, at)
            self._queued.add(at)

    def __iter__(self) -> Iterator[datetime]:
        while self._pending:
            self.now = heappop(self._pending)
            self._queued.remove(self.now)
            yield self.now

    def order_deadlines(self, service: PortfolioService) -> None:
        latencies = {engine.risk.simulated_latency for engine in service.engines.values()}
        for account in service.ledger.accounts():
            account_id = account.account_id
            for order in service.ledger.orders(account_id, ACTIVE_STATUSES):
                self.schedule(order.expires_at)
                for latency in latencies:
                    self.schedule(order.submitted_at + (latency or datetime.resolution))
            for lot in service.ledger.lots(account_id):
                fill = service.ledger.fill_by_id(account_id, lot.lot_id)
                if fill is not None:
                    self.schedule(service.ledger.order(fill.order_id).hold_until)


class RecordedFeed:
    """Clock-controlled execution fixture with synthetic prices and exchange-sized book quotes."""

    def __init__(self, *, feed: str = "iex") -> None:
        self.feed = feed
        self.current: dict[str, Quote] = {}
        self._availability: dict[str, datetime] = {}
        self.symbols: tuple[str, ...] = ()

    async def set_symbols(self, symbols) -> tuple[str, ...]:
        self.symbols = tuple(dict.fromkeys(symbols))
        return self.symbols

    def tick(self, at: datetime, *, shift: float = 0, size: int = 2) -> None:
        for symbol in sorted(set(self.symbols) | {"SLX", "SPY", "QQQ"}):
            mid = (500.0 if symbol in {"SPY", "QQQ"} else 50.0) + shift
            self.current[symbol] = Quote(
                ticker=symbol,
                timestamp=at,
                received_at=at,
                bid=mid - 0.04,
                ask=mid + 0.04,
                source="alpaca_ws",
                feed="iex",
                realtime=True,
                connection=1,
                ask_size=size,
                bid_size=size,
                conditions=("R",),
            )

    def observe(self, quote: Quote, available_at: datetime) -> None:
        # Display/reference snapshots do not invalidate a separately maintained live stream quote.
        if quote.source != "alpaca_ws" or quote.feed != self.feed:
            return
        previous = self.current.get(quote.ticker)
        if previous is None or (quote.timestamp, quote.timestamp_ns, available_at, quote.received_at) > (
            previous.timestamp,
            previous.timestamp_ns,
            self._availability.get(quote.ticker, previous.received_at),
            previous.received_at,
        ):
            self.current[quote.ticker] = quote
            self._availability[quote.ticker] = available_at

    def observed(self, ticker: str, now: datetime) -> Quote | None:
        quote = self.current.get(ticker)
        return quote if quote and self._availability.get(ticker, quote.received_at) <= now else None

    def fillable(self, ticker: str, now: datetime, max_age: timedelta):
        quote = self.observed(ticker, now)
        return quote if quote and quote.fillable(now, max_age) else None

    def health(self) -> dict:
        return {"feed": "fixture", "connected": True, "subscribed": sorted(self.symbols)}


class RecordedAssets:
    def __init__(self, *, fixture: bool = False) -> None:
        self.fixture = fixture
        self.current = (
            {
                name: AssetCapabilities(marginable=True, shortable=True, easy_to_borrow=True)
                for name in ("SLX", "SPY", "QQQ")
            }
            if fixture
            else {}
        )

    async def get(self, symbol: str) -> AssetCapabilities:
        return self.current.get(symbol, AssetCapabilities(tradable=self.fixture, fractionable=self.fixture))


@dataclass
class Fixture:
    root: Path
    settings: Settings
    quotes: RecordedFeed
    fx: FXRate | None
    assets: RecordedAssets

    def start(self) -> PortfolioService:
        from portfolio.service import risk_from_settings

        ledger = PortfolioLedger(self.root / "portfolio.sqlite3")
        journal = DecisionJournal(self.root / "portfolio_events.sqlite3")
        engines = {}
        risk = risk_from_settings(self.settings)
        for scenario in scenarios(self.settings):
            limits = scenario_risk(scenario, risk)
            engines[scenario.code] = PortfolioEngine(
                ledger,
                self.quotes,
                ShadowBroker(
                    ideal=scenario.mode == "ideal",
                    assets=self.assets,
                    slippage_bps=scenario.cost_bps,
                    commission_per_share=self.settings.portfolio_commission_per_share,
                ),
                risk=limits,
                account_ids=[f"{scenario.code}:fixture"],
            )
        service = PortfolioService(
            self.settings, ledger, journal, self.quotes, None, engines, version="fixture"
        )
        service.fx = self.fx
        return service


async def replay_portfolio() -> dict:
    research = await run_dry_run()
    payload = research["result"]
    evidence = payload["execution_event"]
    with TemporaryDirectory(prefix="alpha-portfolio-replay-") as directory:
        root = Path(directory)
        settings = ReplaySettings(
            data_dir=root,
            portfolio_paper_enabled=False,
            portfolio_synthetic_enabled=True,
            portfolio_block_chase_risk=False,
        )
        tape = RecordedFeed()
        fx = FXRate(
            START - timedelta(days=1),
            Decimal("7.2"),
            "https://example.org/fx-fixture",
            "offline fixture",
            (START - timedelta(days=1)).date(),
            START - timedelta(days=1),
        )
        fixture = Fixture(root, settings, tape, fx, RecordedAssets(fixture=True))
        end = START + timedelta(seconds=69)
        inputs = {START + timedelta(seconds=second): second for second in range(70)}
        clock = ReplayClock(START, end, settings=settings)
        for at in inputs:
            clock.schedule(at)
        service = fixture.start()
        try:
            for _ in range(2):
                service.journal.accept(evidence["event_id"], json.dumps(payload), START)
            before = 0
            for now in clock:
                second = inputs.get(now)
                if second is not None:
                    if second == 2:
                        service.ledger.close()
                        service.journal.close()
                        service = fixture.start()
                    if second == 35:
                        before = len(service.ledger.fills("A:fixture"))
                        service.control("flatten")
                    tape.tick(now, shift=0 if second < 2 else 0.25 if second < 35 else 0.5)
                await service.step(now)
                clock.order_deadlines(service)
            return {
                "mode": "offline fixture, real published policy text",
                "block_chase_risk": settings.portfolio_block_chase_risk,
                "execution_config_sha256": execution_config_hash(execution_config(settings)),
                "official_source": research["source"],
                "proposal_event_id": evidence["event_id"],
                "fills_before_flatten": before,
                "open_positions_after_flatten": len(service.ledger.positions("A:fixture")),
                "report": service.dashboard(end),
            }
        finally:
            service.ledger.close()
            service.journal.close()
