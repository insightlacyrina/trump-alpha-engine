"""Project the current Kuzu exposure graph and persisted trade proposals into the UI."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

import duckdb
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from common.models import Probability, RawEvent
from storage.graph import PolicyGraph

router = APIRouter(prefix="/api/graph", tags=["graph-pulse"])
LOGGER = logging.getLogger(__name__)
INDUSTRY_DIRECTIONS = {"positive": "long", "negative": "short"}


class PolicyCenterEvent(BaseModel):
    id: str
    title: str
    published_at: str
    confidence: Probability | None = None
    summary: str
    source_url: str | None = None


class IndustryExposureNode(BaseModel):
    id: str
    name: str
    exposure_delta_pct: float | None = None
    weight: Probability
    direction: Literal["long", "short", "neutral"]


class ProposalOrbitNode(BaseModel):
    id: str
    ticker: str
    industry_id: str
    direction: Literal["long", "short"]
    delta_pct: float | None = None
    confidence: Probability | None = None
    scheme_id: str | None = None
    experiment_id: str | None = None


class PulseKpis(BaseModel):
    trigger_rate_pct: float | None = None
    win_rate_30d_pct: float | None = None
    sync_latency_ms: int | None = None
    active_proposals_count: int | None = None


class GraphPulseResponse(BaseModel):
    mode: Literal["live", "degraded", "demo"]
    center_event: PolicyCenterEvent | None = None
    industries: list[IndustryExposureNode] = Field(default_factory=list)
    proposals: list[ProposalOrbitNode] = Field(default_factory=list)
    kpis: PulseKpis = Field(default_factory=PulseKpis)


def demo_pulse() -> GraphPulseResponse:
    return GraphPulseResponse(
        mode="demo",
        center_event=PolicyCenterEvent(
            id="P-204",
            title="P-204 关税备忘录",
            published_at="2026-11-29T17:15:00Z",
            confidence=0.86,
            summary="关税预期升温，工业金属与本土能源敞口上调至 +18.4%",
        ),
        industries=[
            IndustryExposureNode(id="IND-METAL", name="工业金属", exposure_delta_pct=18.4, weight=0.88, direction="long"),
            IndustryExposureNode(id="IND-ENERGY", name="本土能源", exposure_delta_pct=12.1, weight=0.82, direction="long"),
            IndustryExposureNode(id="IND-SEMI", name="半导体供应链", exposure_delta_pct=-9.5, weight=0.79, direction="short"),
            IndustryExposureNode(id="IND-RETAIL", name="跨境零售", exposure_delta_pct=-6.2, weight=0.64, direction="short"),
        ],
        proposals=[
            ProposalOrbitNode(id="PROP-1", ticker="XOM", industry_id="IND-ENERGY", direction="long", delta_pct=4.6, confidence=0.86, scheme_id="SCHEME-A", experiment_id="EXP-14"),
            ProposalOrbitNode(id="PROP-2", ticker="FCX", industry_id="IND-METAL", direction="long", delta_pct=5.1, confidence=0.84, scheme_id="SCHEME-A", experiment_id="EXP-14"),
            ProposalOrbitNode(id="PROP-3", ticker="LMT", industry_id="IND-ENERGY", direction="long", delta_pct=2.9, confidence=0.81, scheme_id="SCHEME-A", experiment_id="EXP-14"),
            ProposalOrbitNode(id="PROP-4", ticker="NVDA", industry_id="IND-SEMI", direction="short", delta_pct=-3.2, confidence=0.78, scheme_id="SCHEME-A", experiment_id="EXP-14"),
            ProposalOrbitNode(id="PROP-5", ticker="AMZN", industry_id="IND-RETAIL", direction="short", delta_pct=-1.4, confidence=0.72, scheme_id="SCHEME-A", experiment_id="EXP-14"),
        ],
        kpis=PulseKpis(
            trigger_rate_pct=22.4,
            win_rate_30d_pct=68.2,
            sync_latency_ms=142,
            active_proposals_count=11,
        ),
    )


def _event_topology(
    event: RawEvent, result: dict, rows: Sequence[dict],
) -> tuple[list[IndustryExposureNode], list[ProposalOrbitNode]]:
    industries = {}
    ticker_paths = {}
    for row in sorted(rows, key=lambda row: -row["weight"]):
        sector = row["sector"]
        ticker_paths.setdefault(row["ticker"], sector)
        if sector not in industries:
            industries[sector] = IndustryExposureNode(
                id=sector, name=sector, weight=row["weight"],
                direction=INDUSTRY_DIRECTIONS.get(row["direction"], "neutral"),
            )

    strategy = result.get("strategy", {})
    checks = {item["ticker"]: item for item in result.get("quant", {}).get("signals", [])}
    proposals = []
    for trade in strategy.get("trades", []):
        ticker = trade["ticker"]
        if ticker not in ticker_paths:
            continue
        check = checks.get(ticker, {})
        proposals.append(ProposalOrbitNode(
            id=check.get("signal_id") or f"{event.id}:{ticker}:{trade['horizon']}", ticker=ticker,
            industry_id=ticker_paths[ticker], direction=trade["direction"],
            delta_pct=check.get("quote", {}).get("move_15m_pct"),
            confidence=strategy.get("implementation_probability"),
        ))
    return list(industries.values()), proposals


async def _fill_topology(api: GraphPulseResponse, graph: PolicyGraph, record: sqlite3.Row) -> None:
    event = RawEvent.model_validate_json(record["parsed"] or record["raw"])
    result = json.loads(record["result"] or "{}")
    screen = json.loads(record["screen"] or "{}")
    strategy = result.get("strategy", {})
    api.center_event = PolicyCenterEvent(
        id=event.id, title=event.title, published_at=event.published_at.isoformat(),
        summary=strategy.get("summary") or result.get("verification", {}).get("summary") or event.title,
        confidence=strategy.get("implementation_probability"), source_url=event.url,
    )
    latency = record["latency_seconds"]
    api.kpis.sync_latency_ms = max(0, round(latency * 1000)) if latency is not None else None
    captured_paths = result.get("execution_event", {}).get("exposures") or screen.get("execution_exposures", [])
    try:
        themes = screen.get("themes") or graph.themes_for(f"{event.title}\n{event.text}")
        paths = await asyncio.to_thread(graph.two_hop, themes)
    except RuntimeError:
        LOGGER.warning("Kuzu pulse query unavailable", exc_info=True)
        api.mode = "degraded"
        paths = []
    api.industries, api.proposals = _event_topology(event, result, paths or captured_paths)


@router.get("/pulse", response_model=GraphPulseResponse)
async def get_graph_pulse(request: Request, demo: bool = False) -> GraphPulseResponse:
    if demo:
        return demo_pulse()
    runner = getattr(request.app.state, "runner", None)
    if runner is None:
        return GraphPulseResponse(mode="degraded")

    response = GraphPulseResponse(mode="live")
    now = datetime.now(UTC)
    since = now - timedelta(days=30)
    try:
        records = runner.state.graph_pulse_events(limit=1)
        response.kpis.trigger_rate_pct = runner.state.graph_pulse_trigger_rate(since)
        if records:
            await _fill_topology(response, runner.pipeline.graph, records[0])
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        LOGGER.warning("Workflow pulse data unavailable", exc_info=True)
        response.mode = "degraded"
    try:
        count, win_rate = await asyncio.to_thread(runner.pipeline.quant.store.graph_pulse_metrics, now, since)
        response.kpis.active_proposals_count = count
        response.kpis.win_rate_30d_pct = win_rate
    except duckdb.Error:
        LOGGER.warning("Paper pulse metrics unavailable", exc_info=True)
        response.mode = "degraded"
    return response
