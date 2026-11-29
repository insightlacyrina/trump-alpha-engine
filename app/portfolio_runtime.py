from __future__ import annotations

import fcntl
import hashlib
import json
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from decimal import Decimal

import httpx

from app.bus import KafkaBus, SQLiteBus
from llm_router.provider import MODEL
from portfolio.actions import CorporateActions
from portfolio.assets import AssetProvider
from portfolio.broker import AlpacaPaperBroker, ShadowBroker
from portfolio.engine import PortfolioEngine, RiskLimits
from portfolio.fx import FXProvider
from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger
from portfolio.quotes import LiveQuotes
from portfolio.service import PortfolioService, scenario_risk, scenarios
from research.pit import PointInTimeStore


def version_for(settings) -> str:
    ignored = {"portfolio_control_token", "portfolio_paper_key", "portfolio_paper_secret"}
    keys = tuple(
        key for key in type(settings).model_fields if key.startswith("portfolio_") and key not in ignored
    )
    model = settings.llama_model
    metadata = model.stat() if model.is_file() else None
    model_settings = settings.model_dump(mode="json", include=set(keys))
    data = dict(model_settings)
    data.update(
        local_model=model.name, local_model_bytes=metadata.st_size if metadata else None,
        cloud_model=MODEL if settings.cloud_enabled else None, decision_rules=2,
    )
    suffix = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:10]
    return f"{settings.portfolio_strategy_version}-{suffix}"


@asynccontextmanager
async def portfolio_runtime(settings, client: httpx.AsyncClient | None = None):
    root = settings.data_dir
    root.mkdir(parents=True, exist_ok=True)
    async with AsyncExitStack() as stack:
        lock = stack.enter_context((root / ".portfolio.lock").open("a"))
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another paper portfolio process is active") from None
        if client is None:
            client = await stack.enter_async_context(httpx.AsyncClient(timeout=httpx.Timeout(12, connect=5)))
        pit = PointInTimeStore(root / "portfolio_pit.duckdb", memory_limit="128MiB")
        stack.callback(pit.close)
        ledger_file = root / "portfolio.sqlite3"
        events_file = root / "portfolio_events.sqlite3"
        ledger = PortfolioLedger(ledger_file)
        stack.callback(ledger.close)
        journal = DecisionJournal(events_file)
        stack.callback(journal.close)
        market_key = settings.alpaca_api_key.get_secret_value()
        market_secret = settings.alpaca_api_secret.get_secret_value()
        paper_key = settings.portfolio_paper_key.get_secret_value()
        paper_secret = settings.portfolio_paper_secret.get_secret_value()
        quotes = LiveQuotes(client, market_key, market_secret, feed=settings.portfolio_feed)
        assets = AssetProvider(client, market_key, market_secret) if market_key and market_secret else None
        intraday = settings.portfolio_intraday_leverage if settings.portfolio_leverage_enabled else Decimal(1)
        overnight = settings.portfolio_overnight_leverage if settings.portfolio_leverage_enabled else Decimal(1)
        risk = RiskLimits(
            intraday_leverage=intraday, overnight_leverage=overnight, max_symbol=settings.portfolio_symbol_limit,
            max_sector=settings.portfolio_sector_limit, maintenance_rate=settings.portfolio_maintenance_ratio,
            max_drawdown=settings.portfolio_drawdown_limit or None, max_quantity=settings.portfolio_max_order_quantity,
            quote_age=timedelta(seconds=settings.portfolio_max_quote_age_seconds),
            simulated_latency=timedelta(milliseconds=settings.portfolio_execution_delay_ms),
            close_assessment_minutes=settings.portfolio_close_assessment_minutes,
            close_restrict_minutes=settings.portfolio_close_restrict_minutes,
            close_reduce_minutes=settings.portfolio_close_reduce_minutes,
            symbol_initial_margin=settings.portfolio_symbol_initial_margin,
            symbol_maintenance_margin=settings.portfolio_symbol_maintenance_margin,
            maintenance_buffer=settings.portfolio_maintenance_buffer, max_positions=settings.portfolio_max_positions,
            min_cash_fraction=settings.portfolio_min_cash_fraction,
            max_spread_fraction=settings.portfolio_max_spread_fraction,
            trailing_stop_fraction=settings.portfolio_trailing_stop_fraction or None,
            benchmark_circuit_fraction=settings.portfolio_benchmark_circuit_fraction or None,
            benchmark_window_seconds=settings.portfolio_benchmark_window_seconds,
        )
        books = {}
        old_ids = [account.account_id for account in ledger.accounts()]
        version = version_for(settings)
        for scenario in scenarios(settings):
            symbol_resolution = scenario_risk(scenario, risk)
            if scenario.mode == "paper":
                broker = AlpacaPaperBroker(paper_key, paper_secret)
            else:
                broker = ShadowBroker(
                    ideal=scenario.mode == "ideal", assets=assets, slippage_bps=scenario.cost_bps,
                    commission_per_share=settings.portfolio_commission_per_share,
                )
            account_ids = {f"{scenario.code}:{version}", *(
                item for item in old_ids if item.startswith(f"{scenario.code}:")
            )}
            books[scenario.code] = PortfolioEngine(
                ledger, quotes, broker, account_ids=account_ids, risk=symbol_resolution,
            )
        topics = ("trade.proposals",)
        bus = (KafkaBus(settings.kafka_bootstrap, topics=topics, group="trump-alpha-portfolio-v1", read_only=True)
               if settings.bus_backend == "kafka" else SQLiteBus(root / "bus.sqlite3", topics=topics))
        await stack.enter_async_context(bus.start())
        portfolio = PortfolioService(settings, ledger, journal, quotes, FXProvider(client), books, version=version, pit=pit)
        actions = CorporateActions(client, market_key, market_secret) if market_key and market_secret else None
        portfolio.start(bus, (ledger_file, events_file), stream=bool(market_key and market_secret), actions=actions)
        stack.push_async_callback(portfolio.stop)
        yield portfolio
