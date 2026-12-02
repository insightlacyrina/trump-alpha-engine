from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from app.bus import SQLiteBus
from app.pipeline import Pipeline, accept_message
from app.state import State
from common.models import RawEvent, Strategy, Trade
from llm_router.quota import Limits, QuotaGate
from llm_router.router import Router

SOURCE = "https://www.govinfo.gov/content/pkg/FR-2025-04-07/html/2025-06063.htm"
# GPO file stamp is Friday April 4 at 11:15 ET. The consolidated HTML was published April 7.
OCCURRED = datetime(2025, 4, 4, 15, 15, tzinfo=UTC)
START = OCCURRED + timedelta(minutes=2)


class ReplayPrices:
    source_name = "synthetic dry-run OHLCV"

    def __init__(self) -> None:
        from quant.calendar import SessionClock

        clock = SessionClock()
        entry = clock.next_entry(START + timedelta(seconds=2))
        self.points = {
            clock.previous_close(START): 100.0,
            OCCURRED - timedelta(minutes=15): 100.0,
            OCCURRED - timedelta(minutes=10): 100.0,
            OCCURRED - timedelta(minutes=5): 101.0,
            OCCURRED: 103.0,
            entry: 103.0,
            **{stamp: value for stamp, value in zip(clock.due_times(entry, completed_bar=True).values(),
                                                     [105.0, 104.0, 107.0], strict=True)},
        }

    async def bars(self, symbols, start, end, *, extended=False):
        return [
            {"symbol": symbol, "timestamp": stamp, "open": price, "high": price,
             "low": price, "close": price, "volume": 1000}
            for symbol in symbols
            for stamp, value in self.points.items()
            if start <= stamp <= end
            for price in [100.0 if symbol == "SPY" else value]
        ]


class ReplayModel:
    def __init__(self) -> None:
        self.strategy_calls = 0

    async def complete(self, prompt, schema):
        if schema is not Strategy:
            raise ValueError("ReplayModel is only for the strategy routing test")
        self.strategy_calls += 1
        assert "14257" in prompt
        return Strategy(
            summary="The order introduces reciprocal import duties and identifies exemptions.",
            rhetoric_probability=0.12, implementation_probability=0.78,
            implementation_reason="The published order specifies tariff timing and exceptions.",
            bull_case="Domestic steel producers could gain pricing power if import competition weakens.",
            bear_case="Exceptions and retaliation can offset protection and reduce end-market demand.",
            falsifiers=["A later rule exempts the relevant supply chain or a court stays implementation."],
            trades=[Trade(ticker="SLX", direction="long", exposure="etf", horizon="1d", stop_loss_pct=2.5,
                          rationale="Test the direction of the steel basket.",
                          invalidation="Steel-specific imports and substitution costs negate the effect.")],
        )


async def run_dry_run() -> dict:
    from redis.asyncio import Redis

    from funnel.service import Funnel
    from parsers.service import Parser
    from quant import QuantEngine
    from storage import MarketStore, PolicyGraph, VectorHistory

    text = files("app").joinpath("fixtures", "eo14257.txt").read_text(encoding="utf-8")
    # Test the real document through the ordinary entrypoint; no external calls.
    event = RawEvent(
        id="fr-2025-06063", source="federal_register", topic="raw.policy", priority="P0",
        title="Executive Order 14257: Regulating Imports With a Reciprocal Tariff",
        text=text, url=SOURCE, published_at=OCCURRED, received_at=START,
        metadata={"public_verified": True, "document_stage": "published", "timestamp_precision": "timestamp",
                  "document_key": "FR-2025-06063", "executive_order_number": "14257", "event_kind": "executive_order"},
    )
    with TemporaryDirectory(prefix="trump-alpha-replay-") as temp, ExitStack() as stack:
        path = Path(temp)
        state = State(path / "workflow.sqlite3")
        stack.callback(state.close)
        graph = PolicyGraph(path / "policy.kuzu")
        stack.callback(graph.close)
        history = VectorHistory(path / "qdrant")
        stack.callback(history.close)
        market = MarketStore(path / "market.duckdb")
        stack.callback(market.close)
        receipt_at = START
        model = ReplayModel()
        async with (httpx.AsyncClient(transport=httpx.MockTransport(no_network)) as client,
                    Redis() as redis, SQLiteBus(path / "bus.sqlite3").start() as bus):
            pipeline = Pipeline(
                state=state, parser=Parser(path / "versions.sqlite3", client),
                funnel=Funnel(path / "funnel.sqlite3"), graph=graph, vector=history,
                quant=QuantEngine(ReplayPrices(), market, receipt_clock=lambda: receipt_at),
                router=Router(QuotaGate(redis, "dry-run", Limits(0, 0, 0)),
                                                                          None, model),
                client=client, batch_seconds=1, cloud_fraction=5, trusted_hosts=set(),
                use_bge=False, use_network=False, replay=True,
            )
            await bus.inject(event)
            await bus.inject(event)
            for msg in bus.unread():
                await accept_message(bus, state, msg, START)
            await pipeline.tick(START)
            receipt_at = START + timedelta(seconds=2)
            await pipeline.tick(receipt_at)
            stored = state.recent()
            if not stored:
                raise RuntimeError("Dry-run produced no completed result")
            result = stored[0]
            followup = datetime(2025, 4, 14, 21, tzinfo=UTC)
            receipt_at = followup
            await pipeline.quant.observe_due(now=followup)
            topics = []
            for row in state.outgoing(followup):
                if row["topic"] in {"enriched.signals", "trade.proposals"}:
                    import json

                    await bus.publish(row["topic"], row["key"], json.loads(row["payload"]))
                    topics.append(row["topic"])
                state.acknowledge(row, followup, True)
            return {"source": SOURCE, "input_characters": len(text), "market_data": pipeline.quant.source,
                    "model_calls": model.strategy_calls, "emitted_topics": topics, "result": result,
                    "paper": pipeline.quant.performance()}


def no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"Unexpected external request to {request.url.host} during dry-run")
