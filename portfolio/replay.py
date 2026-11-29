from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from app.dry_run import run_dry_run
from common.config import Settings
from portfolio.broker import AssetCapabilities, ShadowBroker
from portfolio.engine import PortfolioEngine, RiskLimits
from portfolio.fx import FXRate
from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger
from portfolio.quotes import Quote
from portfolio.service import PortfolioService, scenario_risk, scenarios

START = datetime(2025, 4, 4, 15, 18, tzinfo=UTC)


class ReplaySettings(Settings):
    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings,
    ):
        return (init_settings,)


class RecordedFeed:
    """Clock-controlled execution fixture with synthetic prices and exchange-sized book quotes."""

    def __init__(self) -> None:
        self.current: dict[str, Quote] = {}
        self.symbols: tuple[str, ...] = ()

    async def set_symbols(self, symbols) -> tuple[str, ...]:
        self.symbols = tuple(dict.fromkeys(symbols))
        return self.symbols

    def tick(self, at: datetime, *, shift: float = 0, size: int = 2) -> None:
        for symbol in set(self.symbols) | {"SLX", "SPY", "QQQ"}:
            mid = (500.0 if symbol in {"SPY", "QQQ"} else 50.0) + shift
            self.current[symbol] = Quote(
                ticker=symbol, timestamp=at, received_at=at, bid=mid - .04, ask=mid + .04,
                source="alpaca_ws", feed="iex", realtime=True, connection=1, ask_size=size, bid_size=size,
                conditions=("R",),
            )

    def fillable(self, ticker: str, now: datetime, max_age: timedelta):
        quote = self.current.get(ticker)
        return quote if quote and quote.fillable(now, max_age) else None

    def health(self) -> dict:
        return {"feed": "fixture", "connected": True, "subscribed": sorted(self.symbols)}


class RecordedAssets:
    def __init__(self, *, fixture: bool = False) -> None:
        self.current = {
            name: AssetCapabilities(marginable=True, shortable=True, easy_to_borrow=True)
            for name in ("SLX", "SPY", "QQQ")
        } if fixture else {}

    async def get(self, symbol: str) -> AssetCapabilities:
        return self.current.get(symbol, AssetCapabilities())


@dataclass
class Fixture:
    root: Path
    settings: Settings
    quotes: RecordedFeed
    fx: FXRate
    assets: RecordedAssets

    def start(self) -> PortfolioService:
        ledger = PortfolioLedger(self.root / "portfolio.sqlite3")
        journal = DecisionJournal(self.root / "portfolio_events.sqlite3")
        engines = {}
        for scenario in scenarios(self.settings):
            limits = scenario_risk(scenario, RiskLimits())
            engines[scenario.code] = PortfolioEngine(
                ledger, self.quotes, ShadowBroker(ideal=scenario.mode == "ideal", assets=self.assets,
                                                  slippage_bps=scenario.cost_bps,
                                                  commission_per_share=self.settings.portfolio_commission_per_share),
                risk=replace(limits, simulated_latency=timedelta(milliseconds=self.settings.portfolio_execution_delay_ms)),
                account_ids=[f"{scenario.code}:fixture"],
            )
        service = PortfolioService(self.settings, ledger, journal, self.quotes, None, engines, version="fixture")
        service.fx = self.fx
        return service


async def replay_portfolio() -> dict:
    research = await run_dry_run()
    payload = research["result"]
    evidence = payload["execution_event"]
    with TemporaryDirectory(prefix="alpha-portfolio-replay-") as directory:
        root = Path(directory)
        settings = ReplaySettings(
            data_dir=root, portfolio_paper_enabled=False, portfolio_synthetic_enabled=True,
            portfolio_block_chase_risk=False,
        )
        tape = RecordedFeed()
        fx = FXRate(START - timedelta(days=1), Decimal("7.2"), "https://example.org/fx-fixture",
                    "offline fixture", (START - timedelta(days=1)).date(), START - timedelta(days=1))
        fixture = Fixture(root, settings, tape, fx, RecordedAssets(fixture=True))
        service = fixture.start()
        try:
            now = START
            for _ in range(2):
                service.journal.accept(evidence["event_id"], json.dumps(payload), now)
            for tick in range(2):
                now = START + timedelta(seconds=tick)
                tape.tick(now)
                await service.step(now)
        finally:
            service.ledger.close()
            service.journal.close()
        service = fixture.start()
        try:
            for tick in range(2, 35):
                now = START + timedelta(seconds=tick)
                tape.tick(now, shift=0.25)
                await service.step(now)
            before = len(service.ledger.fills("A:fixture"))
            service.control("flatten")
            for tick in range(35, 70):
                now = START + timedelta(seconds=tick)
                tape.tick(now, shift=0.5)
                await service.step(now)
            return {
                "mode": "offline fixture, real published policy text",
                "block_chase_risk": settings.portfolio_block_chase_risk, "official_source": research["source"],
                "proposal_event_id": evidence["event_id"], "fills_before_flatten": before,
                "open_positions_after_flatten": len(service.ledger.positions("A:fixture")),
                "report": service.dashboard(now),
            }
        finally:
            service.ledger.close()
            service.journal.close()
