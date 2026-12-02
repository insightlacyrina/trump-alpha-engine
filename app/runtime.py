from __future__ import annotations

import asyncio
import fcntl
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import exchange_calendars
import httpx
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.alerts import Alerts
from app.bus import KafkaBus, SQLiteBus
from app.pipeline import Pipeline, accept_message
from app.state import State
from app.volatility import sync_vix
from common.config import Settings
from common.local import LocalModel
from ingestion.service import CursorStore
from llm_router.context import OFFICIAL_HOSTS
from llm_router.provider import MODEL, Gemini
from llm_router.quota import EASTERN, Limits, QuotaGate
from llm_router.router import Router

LOGGER = logging.getLogger(__name__)


def csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def make_redis(url: str) -> Redis:
    return Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)


def as_location(setting: str, data_dir: Path) -> str | Path:
    return data_dir / "qdrant" if setting == "embedded" else setting


@asynccontextmanager
async def runtime(settings: Settings) -> AsyncIterator[Runtime]:
    from funnel.service import Funnel
    from parsers.service import Parser
    from quant import AlpacaIEXQuotes, QuantEngine, YFinanceMarket
    from research.pit import PointInTimeStore
    from storage import MarketStore, PolicyGraph, VectorHistory

    root = settings.data_dir
    root.mkdir(parents=True, exist_ok=True)
    async with AsyncExitStack() as stack:
        lockfile = stack.enter_context((root / ".runtime.lock").open("a"))
        try:
            fcntl.flock(lockfile.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"Another engine is using {root}") from None
        pit = PointInTimeStore(root / "research_pit.duckdb", memory_limit="128MiB")
        stack.callback(pit.close)
        state = State(root / "workflow.sqlite3")
        stack.callback(state.close)
        client = await stack.enter_async_context(httpx.AsyncClient(
            timeout=httpx.Timeout(15, connect=5), headers={"User-Agent": "trump-alpha-engine/0.2"},
        ))
        local = LocalModel(settings.llama_bin, settings.llama_model, settings.llama_gpu_layers)
        approved_hosts = {host.lower() for host in csv(settings.trusted_public_hosts)}
        if settings.portfolio_truth_enabled:
            approved_hosts.add("www.trumpstruth.org")
        parser = Parser(root / "versions.sqlite3", client, attachment_hosts=approved_hosts)
        funnel = Funnel(root / "funnel.sqlite3", local=local, finbert_path=settings.finbert_path,
                        bge_path=settings.bge_path)
        for component in (parser, funnel):
            close = getattr(component, "close", None)
            if close:
                stack.callback(close)
        has_bge = all((settings.bge_path / name).is_file() for name in ("model.onnx", "tokenizer.json"))
        graph = PolicyGraph(root / "policy.kuzu")
        stack.callback(graph.close)
        market_store = MarketStore(root / "market.duckdb")
        stack.callback(market_store.close)
        history = VectorHistory(
            as_location(settings.qdrant_location, root),
            collection="public_history_bge_small" if has_bge else "public_history_hash",
        )
        stack.callback(history.close)
        redis = make_redis(settings.redis_url)
        stack.push_async_callback(redis.aclose)
        provider = (Gemini(settings.gemini_api_key.get_secret_value(), settings.google_project_number,
                           settings.gemini_max_output_tokens, settings.google_application_credentials)
                    if settings.cloud_enabled else None)
        if provider:
            stack.push_async_callback(provider.close)
        gate = QuotaGate(redis, settings.google_project_number or "disabled",
                         Limits(settings.gemini_rpm, settings.gemini_tpm, settings.gemini_rpd))
        quote_source = None
        if settings.alpaca_api_key.get_secret_value() and settings.alpaca_api_secret.get_secret_value():
            quote_source = AlpacaIEXQuotes(client, settings.alpaca_api_key.get_secret_value(),
                                          settings.alpaca_api_secret.get_secret_value())
        quant = QuantEngine(YFinanceMarket(), market_store, quote_source=quote_source)
        cursors = CursorStore(root / "cursors.sqlite3")
        pipeline = Pipeline(
            state=state, parser=parser, funnel=funnel, graph=graph, vector=history, quant=quant,
            router=Router(gate, provider, local, state.claim_cloud_attempt), client=client, batch_seconds=settings.cloud_batch_seconds,
            cloud_fraction=settings.cloud_fraction_pct, trusted_hosts=approved_hosts, use_bge=has_bge, pit=pit,
            collector_origin=cursors.contains,
        )
        bus = (KafkaBus(settings.kafka_bootstrap, **settings.kafka_options()) if settings.bus_backend == "kafka"
               else SQLiteBus(root / "bus.sqlite3"))
        await stack.enter_async_context(bus.start())
        runner = Runtime(settings, pipeline, bus, Alerts(client, settings), gate, client, cursors=cursors)
        if settings.portfolio_enabled:
            from app.portfolio_runtime import portfolio_runtime

            runner.portfolio = await stack.enter_async_context(portfolio_runtime(settings, client))
        await runner.start()
        stack.push_async_callback(runner.stop)
        yield runner


class Runtime:
    def __init__(self, settings: Settings, pipeline: Pipeline, bus, alerts: Alerts,
                 gate: QuotaGate, client: httpx.AsyncClient, *, cursors: CursorStore) -> None:
        self.settings = settings
        self.pipeline = pipeline
        self.state = pipeline.state
        self.bus = bus
        self.alerts = alerts
        self.gate = gate
        self.client = client
        self.cursors = cursors
        self.portfolio = None
        self.tasks: list[asyncio.Task] = []
        self.problems: dict[str, str] = {}

    async def start(self) -> None:
        from ingestion.plugins import (
            Edgar,
            FederalRegister,
            GdeltDiscovery,
            OgeDisclosures,
            RSSFeed,
            TrumpTruthRSS,
            TruthSocialArchive,
            WhiteHouseActions,
        )
        from ingestion.service import Ingestor

        sources = []
        if self.settings.federal_register_enabled:
            sources.append(FederalRegister(self.client))
            sources.append(FederalRegister(self.client, inspection=True))

        if self.settings.sec_user_agent:
            sources.append(Edgar(self.client, self.settings.sec_user_agent, csv(self.settings.sec_ciks)))
        if self.settings.oge_index_url:
            sources.append(OgeDisclosures(self.client, self.settings.oge_index_url))
        if self.settings.portfolio_white_house_enabled:
            sources.append(WhiteHouseActions(self.client))
        if self.settings.portfolio_truth_enabled:
            sources.append(TrumpTruthRSS(self.client))
        if self.settings.portfolio_truth_archive_enabled:
            sources.append(TruthSocialArchive(self.client))
        if self.settings.portfolio_gdelt_query:
            sources.append(GdeltDiscovery(self.client, query=self.settings.portfolio_gdelt_query))
        for url in csv(self.settings.rss_urls):
            sources.append(RSSFeed(
                self.client, url, trusted_hosts=OFFICIAL_HOSTS | self.pipeline.trusted_hosts,
            ))
        self.ingestor = Ingestor(self.bus, self.cursors)
        self.spawn("broker", self.ingest_bus)
        self.spawn("pipeline", lambda: self.periodic(self.tick, 1))
        self.spawn("outbox", lambda: self.periodic(self.drain, 2))
        self.spawn("observations", lambda: self.periodic(self.observe, 60))
        if self.settings.cboe_vix_enabled:
            self.spawn("vix", lambda: self.periodic(self.refresh_vix, 21_600))
        if self.settings.review_enabled:
            self.spawn("review", lambda: self.periodic(self.review, 15))
        for source in sources:
            self.spawn("source:" + source.name, lambda source=source: self.ingestor.run([source]))

    def spawn(self, name: str, job: Callable[[], Awaitable]) -> None:
        self.tasks.append(asyncio.create_task(self.supervise(name, job), name=name))

    async def supervise(self, name: str, job: Callable[[], Awaitable]) -> None:
        delay = 1
        while True:
            try:
                await job()
                self.problems.pop(name, None)
                return
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("%s interrupted (%s)", name, type(exc).__name__)
                self.problems[name] = type(exc).__name__
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        close = getattr(self.cursors, "close", None)
        if close:
            close()

    async def ingest_bus(self) -> None:
        async for message in self.bus.messages():
            await accept_message(self.bus, self.state, message, datetime.now(UTC), collector_origin=self.cursors.contains)

    async def periodic(self, job: Callable[[], Awaitable], seconds: int) -> None:
        name = asyncio.current_task().get_name()
        while True:
            try:
                await job()
                self.problems.pop(name, None)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("%s deferred (%s)", name, type(exc).__name__)
                self.problems[name] = type(exc).__name__
            await asyncio.sleep(seconds)

    async def tick(self) -> None:
        await self.pipeline.tick(datetime.now(UTC))

    async def drain(self) -> None:
        now = datetime.now(UTC)
        for row in self.state.outgoing(now):
            payload = json.loads(row["payload"])
            success = False
            try:
                if row["topic"] in {"telegram", "feishu"}:
                    await self.alerts.send(row["topic"], payload)
                else:
                    await self.bus.publish(row["topic"], row["key"], payload)
                success = True
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Outbox %s deferred (%s)", row["topic"], type(exc).__name__)
            self.state.acknowledge(row, now, success)

    async def refresh_vix(self) -> None:
        await sync_vix(self.client, self.pipeline.quant.store, datetime.now(UTC))

    async def observe(self) -> None:
        await self.pipeline.quant.observe_due(now=datetime.now(UTC))

    async def review(self) -> None:
        now = datetime.now(UTC)
        eastern = now.astimezone(EASTERN)
        date = eastern.date()
        if eastern.time() < time(12, 45):
            return
        calendar = exchange_calendars.get_calendar("XNYS")
        if not calendar.is_session(date.isoformat()):
            return
        closing = calendar.session_close(date.isoformat()).to_pydatetime()
        start = datetime.combine(date, time(), EASTERN)
        if closing - timedelta(minutes=5) <= now < closing:
            await self.pipeline.daily_review(date.isoformat(), now, start)
        elif self.portfolio and now >= closing + timedelta(minutes=1):
            from portfolio.review import write_private_review

            destination = self.settings.data_dir / "private_reviews" / (date.isoformat() + ".json")
            if not destination.exists():
                await write_private_review(
                    destination, self.portfolio, self.pipeline.router, start, closing,
                    historical=self.pipeline.quant.performance(), quality={
                        "sources": self.ingestor.health.copy(), "portfolio": self.portfolio.health.copy(),
                        "pipeline": self.state.status(),
                    },
                )

    async def dashboard(self) -> dict:
        quota = {"model": MODEL, "configured": self.settings.cloud_enabled, "ledger": "local_reservations"}
        if self.settings.cloud_enabled:
            try:
                quota.update((await self.gate.status(datetime.now(UTC))).as_dict())
            except RedisError:
                quota["decision"] = "redis_unavailable"
        recent = [row for row in self.state.recent(100)
                  if "strategy" in row or "verification" in row][:15]
        return {
            "quota": quota, "pipeline": self.state.status(), "problems": self.problems.copy(),
            "performance": self.pipeline.quant.performance(), "recent": recent,
            "review": self.state.latest_review(), "market_data": self.pipeline.quant.source,
            "sources": self.ingestor.health.copy(),
        }
