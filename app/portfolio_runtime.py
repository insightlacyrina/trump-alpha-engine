from __future__ import annotations

import fcntl
import hashlib
import json
from contextlib import AsyncExitStack, asynccontextmanager

import httpx

from app.bus import KafkaBus, SQLiteBus
from llm_router.provider import MODEL
from portfolio.actions import CorporateActions
from portfolio.assets import AssetProvider
from portfolio.broker import AlpacaPaperBroker, ShadowBroker
from portfolio.engine import PortfolioEngine
from portfolio.fx import FXProvider
from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger
from portfolio.paper import PaperAccountBinding
from portfolio.quotes import LiveQuotes
from portfolio.service import PortfolioService, risk_from_settings, scenario_risk, scenarios
from research.pit import PointInTimeStore


def version_for(settings) -> str:
    # These settings refine the existing strategy books in place rather than opening new accounts.
    ignored = {
        "portfolio_control_token", "portfolio_paper_key", "portfolio_paper_secret",
        "portfolio_risk_warning_drawdown", "portfolio_recovery_max_gross", "portfolio_recovery_loss_limit",
        "portfolio_risk_approval_token", "portfolio_surprise_enabled", "portfolio_surprise_exploration_enabled",
        "portfolio_adaptive_fixed_enabled", "portfolio_cash_cny_enabled", "portfolio_daily_levered_spy_enabled",
    }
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


def persistent_books(ledger, journal, settings, version: str) -> dict[str, str]:
    accounts = ledger.accounts()
    installed = {account.account_id for account in accounts}
    stored = journal.get("account_identity_map") or {}
    mapping = {}
    for scenario in scenarios(settings):
        code = scenario.code
        remembered = stored.get(code)
        remote = journal.get("paper_broker_binding") if code == "P" else None
        desired = f"{code}:{version}"
        candidates = [a for a in accounts if a.account_id.startswith(code + ":")]
        if remote:
            mapping[code] = remote["book"]
        elif remembered in installed:
            mapping[code] = remembered
        elif desired in installed:
            mapping[code] = desired
        else:
            mapping[code] = max(candidates, key=lambda x: (x.opened_at, x.account_id)).account_id if candidates else (
                "P:alpaca-paper" if code == "P" else desired
            )
    merged = stored | mapping
    if merged != stored:
        journal.set(account_identity_map=merged)
    return mapping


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
        risk = risk_from_settings(settings)
        books = {}
        old_ids = [account.account_id for account in ledger.accounts()]
        version = version_for(settings)
        bindings = persistent_books(ledger, journal, settings, version)
        active = {item.code: item for item in scenarios(settings)}
        catalog = scenarios(settings.model_copy(update={
            "portfolio_surprise_enabled": True, "portfolio_surprise_exploration_enabled": True,
            "portfolio_adaptive_fixed_enabled": True, "portfolio_cash_cny_enabled": True,
            "portfolio_daily_levered_spy_enabled": True, "portfolio_synthetic_enabled": True,
            "portfolio_paper_enabled": True,
        }))
        retained = {item.code: item for item in catalog if any(x.startswith(item.code + ":") for x in old_ids)}
        paper_ids = {identity for identity in old_ids if identity.startswith("P:")}
        paper_credentials_missing = (paper_ids or settings.portfolio_paper_enabled) and not (paper_key and paper_secret)
        paper_guard = None
        for scenario in (retained | active).values():
            symbol_resolution = scenario_risk(scenario, risk)
            account_ids = {item for item in old_ids if item.startswith(f"{scenario.code}:")}
            if scenario.code in bindings:
                account_ids.add(bindings[scenario.code])
            if scenario.mode == "paper":
                if paper_credentials_missing:
                    continue
                broker = AlpacaPaperBroker(paper_key, paper_secret)
                remote = journal.get("paper_broker_binding") or {}
                entry_book = remote.get("book") or bindings.get("P") or max(
                    (account for account in ledger.accounts() if account.account_id in account_ids),
                    key=lambda account: (account.opened_at, account.account_id),
                ).account_id
                account_ids.add(entry_book)
                paper_guard = PaperAccountBinding(
                    broker, ledger, journal, account_ids, entry_book, allow_entries="P" in active,
                )
            else:
                broker = ShadowBroker(
                    ideal=scenario.mode == "ideal", assets=assets, slippage_bps=scenario.cost_bps,
                    commission_per_share=settings.portfolio_commission_per_share,
                )
            books[scenario.code] = PortfolioEngine(
                ledger, quotes, broker, account_ids=account_ids, risk=symbol_resolution,
                paper_binding=paper_guard if scenario.mode == "paper" else None,
            )
        topics = ("trade.proposals",)
        bus = (KafkaBus(settings.kafka_bootstrap, topics=topics, group="trump-alpha-portfolio-v1", read_only=True,
                        **settings.kafka_options(read_only=True))
               if settings.bus_backend == "kafka" else SQLiteBus(root / "bus.sqlite3", topics=topics))
        await stack.enter_async_context(bus.start())
        portfolio = PortfolioService(settings, ledger, journal, quotes, FXProvider(client), books, version=version, pit=pit, shadow_pilots=True,
                                     account_bindings=bindings)
        if paper_credentials_missing:
            portfolio.health["paper_reconciliation"] = "alpaca_paper_credentials_required"
        actions = CorporateActions(client, market_key, market_secret) if market_key and market_secret else None
        portfolio.start(bus, (ledger_file, events_file), stream=bool(market_key and market_secret), actions=actions)
        stack.push_async_callback(portfolio.stop)
        yield portfolio
