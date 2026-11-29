from __future__ import annotations

import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from portfolio.broker import AssetCapabilities
from portfolio.fx import FXRate
from portfolio.quotes import Quote
from portfolio.replay import Fixture, RecordedAssets, RecordedFeed, ReplaySettings
from quant.calendar import utc
from research.validation import MODES

REPLAY_MODES = MODES - {"forward_paper"}


async def portfolio_replay(
    payload: dict, *, slippage_bps: Decimal = Decimal(2), latency_ms: int = 400,
    block_chase_risk: bool = True,
) -> dict:
    mode = payload["mode"]
    if mode not in REPLAY_MODES or not payload.get("data_version"):
        raise ValueError("Replay requires explicit historical or fixture provenance and a dataset version")
    timeline = defaultdict(lambda: {"quotes": [], "events": [], "fx": [], "assets": []})
    for asset in payload.get("assets", []):
        available = utc(asset["available_at"])
        flags = asset["capabilities"]
        if not asset["source"] or not asset["data_version"] or not all(
            type(flags[key]) is bool for key in ("tradable", "marginable", "shortable", "easy_to_borrow", "fractionable")
        ):
            raise ValueError("Historical asset capabilities require declared provenance and boolean flags")
        timeline[available]["assets"].append((asset["ticker"], AssetCapabilities(**flags)))
    for record in payload["quotes"]:
        market_at = utc(record["timestamp"])
        received = utc(record["received_at"])
        available = utc(record.get("available_at") or received)
        if not market_at <= received <= available:
            raise ValueError("Misordered quote times")
        quote = Quote(
            ticker=record["ticker"], timestamp=market_at, received_at=available,
            bid=float(record["bid"]), ask=float(record["ask"]), source=record["source"],
            feed=record["feed"], realtime=bool(record["realtime"]), connection=int(record.get("connection", 1)),
            ask_size=int(record["ask_size"]), bid_size=int(record["bid_size"]),
            conditions=tuple(record.get("conditions", ())), timestamp_ns=int(record.get("timestamp_ns", 0)),
        )
        timeline[available]["quotes"].append(quote)
    for event in payload["events"]:
        at = utc(event["available_at"])
        if utc(event["payload"]["execution_event"]["inferred_at"]) > at:
            raise ValueError("Event inference unavailable when replay scheduled")
        timeline[at]["events"].append(event)
    for record in payload["fx"]:
        available = utc(record["available_at"])
        observed = utc(record["observed_at"])
        rate = Decimal(record["rate"])
        if observed > available or not rate.is_finite() or rate <= 0:
            raise ValueError("Invalid FX input chronology or value")
        timeline[available]["fx"].append(FXRate(
            observed, rate, record["url"], record["source"], observed.date(), available,
        ))
    if not timeline or not payload["fx"]:
        raise ValueError("Replay requires observations and a historical FX reference")
    feed = RecordedFeed()
    assets = RecordedAssets(fixture=mode == "offline_fixture")
    with TemporaryDirectory(prefix="alpha-validation-") as work:
        settings = ReplaySettings(
            data_dir=Path(work), portfolio_paper_enabled=False,
            portfolio_slippage_bps=slippage_bps, portfolio_execution_delay_ms=latency_ms,
            portfolio_block_chase_risk=block_chase_risk,
        )
        first_fx = min((fx for row in timeline.values() for fx in row["fx"]), key=lambda item: item.fetched_at)
        service = Fixture(Path(work), settings, feed, first_fx, assets).start()
        service.fx = None
        try:
            for now, row in sorted(timeline.items()):
                assets.current.update(row["assets"])
                if row["fx"]:
                    service.fx = max(row["fx"], key=lambda item: item.timestamp)
                for quote in sorted(row["quotes"], key=lambda item: (item.timestamp, item.timestamp_ns)):
                    existing = feed.current.get(quote.ticker)
                    if existing is None or (quote.timestamp, quote.timestamp_ns) > (
                        existing.timestamp, existing.timestamp_ns
                    ):
                        feed.current[quote.ticker] = quote
                for event in sorted(row["events"], key=lambda item: item["event_id"]):
                    service.journal.accept(event["event_id"], json.dumps(event["payload"]), now)
                await service.step(now)
            report = service.dashboard(max(timeline))
        finally:
            service.ledger.close()
            service.journal.close()
    return {
        "mode": mode, "data_version": payload["data_version"],
        "modern_llm_knowledge": mode == "historical_modern_llm",
        "execution_latency_ms": latency_ms, "slippage_bps": slippage_bps, "block_chase_risk": block_chase_risk,
        "as_of": max(timeline), "report": report,
    }
