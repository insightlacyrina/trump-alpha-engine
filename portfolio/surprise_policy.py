"""Point-in-time entry policy for matched, cost-adjusted event returns."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from portfolio.decision import ONE, ZERO, decimal
from research.surprise import (
    BookObservation,
    EmpiricalReturn,
    Evidence,
    ExecutionCosts,
    MarketContext,
    NormalizedValue,
    ReturnWindow,
    analyze_surprise,
)

HOLD_DAYS = {"1h": Decimal(1) / 24, "1d": ONE, "5d": Decimal(5)}


@dataclass(frozen=True, slots=True)
class EntryEvidence:
    status: Literal["evidence_backed", "exploratory", "rejected"]
    reason: str
    expected_net: Decimal | None = None
    net_lower_bound: Decimal | None = None
    independent_clusters: int = 0
    standardized_surprise: float | None = None
    observed_delay_seconds: float | None = None
    cost_basis: dict | None = None

    def details(self) -> dict:
        return asdict(self)


def _evidence(value: dict | None) -> Evidence | None:
    if not value:
        return None
    value = dict(value)
    value["value"] = NormalizedValue(**value["value"]) if value.get("value") else None
    return Evidence(**value)


def _window(value: dict | None) -> ReturnWindow | None:
    return ReturnWindow(**value) if value else None


def assess_entry(payload, evidence, idea, quote, observed_at: datetime, leverage: Decimal, settings) -> EntryEvidence:
    delay = (observed_at - evidence.first_seen_at).total_seconds()
    if not 0 <= delay <= min(settings.portfolio_max_event_age_seconds, 300):
        return EntryEvidence("rejected", "outside_research_latency_budget", observed_delay_seconds=delay)
    record = payload.get("research_surprise", {}).get(idea.symbol, {}).get(idea.horizon)
    if not record:
        meaningful = evidence.substantive and evidence.novelty >= Decimal(".70")
        return EntryEvidence("exploratory" if meaningful else "rejected", "no_matched_return_sample",
                             observed_delay_seconds=delay)
    event_at = evidence.published_at
    direction = "short" if idea.short else "long"
    try:
        packet = datetime.fromisoformat(record["as_of"])
        if datetime.fromisoformat(record["event_at"]) != event_at or not event_at <= packet <= observed_at:
            return EntryEvidence("rejected", "noncausal_research_packet", observed_delay_seconds=delay)
        bid, ask = decimal(quote.bid), decimal(quote.ask)
        midpoint = (bid + ask) / 2
        if not quote.fillable(observed_at, timedelta(seconds=settings.portfolio_max_quote_age_seconds)) or midpoint <= ZERO:
            return EntryEvidence("rejected", "unusable_execution_quote", observed_delay_seconds=delay)
        market = record.get("market") or {}
        context = MarketContext(
            direction=direction,
            pre_event=_window(market.get("pre_event")),
            reaction=_window(market.get("reaction")),
            opening_gap=_window(market.get("opening_gap")),
            quote=BookObservation(quote.timestamp, quote.received_at, quote.bid, quote.ask,
                                  quote.bid_size, quote.ask_size, quote.source, quote.realtime),
        )
        empirical = EmpiricalReturn(**record["empirical"]) if record.get("empirical") else None
        known_cost = ExecutionCosts(**record["costs"]) if record.get("costs") else None
        cost = known_cost
        if cost is not None and cost.total is not None:
            horizon = HOLD_DAYS[idea.horizon]
            financing = settings.portfolio_margin_apr * max(ZERO, ONE - ONE / max(ONE, leverage)) * horizon / 365
            borrow = settings.portfolio_symbol_borrow_apr.get(idea.symbol, settings.portfolio_borrow_apr) * horizon / 365
            cost = replace(
                cost, spread=max(cost.spread, float((ask - bid) / midpoint)),
                slippage=max(cost.slippage, float(settings.portfolio_slippage_bps / 5000)),
                commission=max(cost.commission, float(2 * settings.portfolio_commission_per_share / midpoint)),
                financing=max(cost.financing, float(financing)),
                borrow=max(cost.borrow, float(borrow) if idea.short else 0.0),
            )
        report = analyze_surprise(
            event_at=event_at, as_of=observed_at, prior=_evidence(record.get("prior")),
            actual=_evidence(record.get("actual")), scale=_evidence(record.get("scale")),
            market=context, empirical=empirical, costs=cost, horizon=idea.horizon, regime="unclassified",
        )
    except (ArithmeticError, TypeError, ValueError, KeyError):
        return EntryEvidence("rejected", "invalid_research_packet", observed_delay_seconds=delay)
    details = {
        "expected_net": decimal(report.expected_net) if report.expected_net is not None else None,
        "net_lower_bound": decimal(report.expected_net_interval[0]) if report.expected_net_interval else None,
        "independent_clusters": int(empirical.effective_clusters) if empirical else 0,
        "standardized_surprise": report.standardized_surprise,
        "observed_delay_seconds": delay,
        "cost_basis": ({
            "source": cost.source, "sum_fraction": cost.total, "broker_latency_ms": settings.portfolio_execution_delay_ms,
        } if cost else None),
    }
    if report.market.price_in == "elevated":
        return EntryEvidence("rejected", "market_already_priced_in", **details)
    if report.market.liquidity in {"poor", "stale"}:
        return EntryEvidence("rejected", "insufficient_book_quality", **details)
    if report.evidence_quality == "observed" and report.difference is not None and (
        report.difference.value == 0 or report.standardized_surprise is not None and abs(report.standardized_surprise) < .2
    ):
        return EntryEvidence("rejected", "observed_surprise_below_threshold", **details)
    if report.expected_net is not None and report.expected_net <= 0:
        return EntryEvidence("rejected", "nonpositive_net_expectancy", **details)
    if report.expected_net_interval and report.expected_net_interval[0] > 0:
        return EntryEvidence("evidence_backed", "positive_cost_adjusted_lower_bound", **details)
    if evidence.substantive and evidence.novelty >= Decimal(".70"):
        return EntryEvidence("exploratory", "positive_lower_bound_unestablished", **details)
    return EntryEvidence("rejected", "insufficient_exploration_evidence", **details)
