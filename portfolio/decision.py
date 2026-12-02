from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal, DecimalException
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from common.models import Ticker
from research.surprise import proposal_net

from .types import QUANTITY_STEP

ZERO = Decimal(0)
ONE = Decimal(1)
Kind = Literal["speech", "executive_order", "tariff", "procurement", "regulation", "reversal",
               "oge_disclosure", "public_filing", "other", "benchmark"]


def decimal(value: object, fallback: Decimal = ZERO) -> Decimal:
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else fallback
    except (ValueError, DecimalException):
        return fallback


def fraction(value: object) -> Decimal:
    return min(ONE, max(ZERO, decimal(value)))


class Exposure(BaseModel):
    ticker: Ticker
    sector: str = "unclassified"
    direction: Literal["positive", "negative", "mixed", "neutral"] = "neutral"
    weight: Decimal = Field(ge=0, le=1, default=ZERO)


class EventEvidence(BaseModel):
    event_id: str = Field(min_length=1, max_length=300)
    source_urls: list[str] = Field(min_length=1, max_length=10)
    published_at: AwareDatetime
    first_seen_at: AwareDatetime
    parsed_at: AwareDatetime
    inferred_at: AwareDatetime
    publication_precision: str = "unknown"
    document_stage: str | None = None
    graph_only: bool = False
    public_verified: bool = False
    confirmation_required: bool = False
    topic: str = ""
    novelty: Decimal = Field(default=ZERO, ge=0, le=1)
    relevance: Decimal = Field(default=ZERO, ge=0, le=1)
    substantive: bool = False
    exposures: list[Exposure] = Field(default_factory=list, max_length=30)


class Decision(BaseModel):
    id: str
    account_id: str
    event_id: str
    event_type: Kind
    source_urls: list[str]
    published_at: AwareDatetime
    first_seen_at: AwareDatetime
    parsed_at: AwareDatetime
    inferred_at: AwareDatetime
    decided_at: AwareDatetime
    filled_at: AwareDatetime | None = None
    symbol: Ticker
    action: Literal["open_long", "open_short", "exit", "skip"]
    leverage: Decimal
    confidence: Decimal
    catalyst_strength: Decimal
    expected_horizon: Literal["1h", "1d", "5d", "hold"]
    expected_return: Decimal | None
    research_signal: dict | None = None
    risk_estimate: dict | None = None
    invalidation_conditions: list[str]
    structured_invalidation: list[Literal["stop_loss", "holding_deadline", "verified_policy_reversal"]] = Field(
        default_factory=list
    )
    invalidation_review: Literal["pending", "none"] = "pending"
    entry_conditions: list[str]
    exit_conditions: list[str]
    position_size: Decimal
    decision_reason: str
    strategy_version: str
    sector: str
    stop_loss_pct: Decimal
    price_hint: Decimal
    title: str = ""


@dataclass(frozen=True)
class Idea:
    symbol: str
    short: bool = False
    sector: str = "unclassified"
    weight: Decimal = ZERO
    horizon: str = "1d"
    stop_loss_pct: Decimal = Decimal(5)
    invalidation: str = "Policy is rescinded, stayed, or does not affect the mapped exposure."


def decision_id(account: str, event_id: str, symbol: str) -> str:
    key = f"{account}\x00{event_id}\x00{symbol}"
    return "ta-" + hashlib.sha256(key.encode()).hexdigest()[:32]


def classify(title: str, evidence: EventEvidence) -> Kind:
    if evidence.graph_only:
        return "oge_disclosure"
    text = title.casefold()
    for kind, words in [
        ("reversal", r"\b(rescind\w*|revok\w*|withdraw\w*|suspend\w*|terminat\w*|repeal\w*)\b"),
        ("tariff", r"\b(tariffs?|duties|import duties|reciprocal trade)\b"),
        ("procurement", r"\b(procurement|federal contracting|contract award)\b"),
        ("regulation", r"\b(regulation|regulatory|licensing|regulat\w*|final rule)\b"),
    ]:
        if re.search(words, text):
            return kind
    if evidence.topic == "raw.sec":
        return "public_filing"
    if evidence.document_stage in {"published", "public_inspection"}:
        return "executive_order"
    if evidence.topic in {"raw.social", "raw.media"}:
        return "speech"
    return "other"


def evidence_from(payload: dict, key: str) -> EventEvidence | None:
    data = payload.get("execution_event")
    if not isinstance(data, dict) or not key:
        return None
    try:
        evidence = EventEvidence.model_validate(data)
    except ValidationError:
        return None
    return evidence if evidence.event_id == key else None


def event_block(payload: dict, evidence: EventEvidence, now: datetime, max_age: timedelta) -> str | None:
    if not evidence.public_verified:
        return "source_not_verified"
    if evidence.graph_only and evidence.publication_precision != "timestamp":
        return "disclosure_release_time_unverified"
    if not evidence.published_at <= evidence.first_seen_at <= evidence.parsed_at <= evidence.inferred_at <= now:
        return "event_timestamps_out_of_order"
    if now - evidence.first_seen_at > max_age:
        return "event_expired"
    verification = payload.get("verification")
    if isinstance(verification, dict) and verification.get("status") == "contradicted":
        return "event_contradicted"
    if (evidence.confirmation_required or evidence.topic in {"raw.social", "raw.media"}) and not (
        isinstance(verification, dict) and verification.get("status") == "confirmed"
    ) and (evidence.confirmation_required or not evidence.substantive):
        return "statement_unconfirmed"
    return None


def ideas_for(payload: dict, evidence: EventEvidence, *, rules_only: bool, allow_shorts: bool) -> list[Idea]:
    signals: dict[str, Exposure] = {}
    for row in sorted(evidence.exposures, key=lambda e: e.weight, reverse=True):
        signals.setdefault(row.ticker, row)
    if rules_only or "strategy" not in payload:
        if not evidence.substantive:
            return []
        return [
            Idea(row.ticker, row.direction == "negative", row.sector, row.weight)
            for row in signals.values()
            if row.direction == "positive" or (allow_shorts and row.direction == "negative")
        ][:3]
    ideas = []
    for trade in payload.get("strategy", {}).get("trades", []):
        row = signals.get(trade["ticker"])
        direction = trade.get("direction")
        horizon = trade.get("horizon")
        if not row or direction not in {"long", "short"} or (direction == "short" and not allow_shorts):
            continue
        if horizon not in {"1h", "1d", "5d"}:
            continue
        ideas.append(Idea(
            row.ticker, direction == "short", row.sector, row.weight, horizon,
            min(Decimal(50), max(ONE, decimal(trade.get("stop_loss_pct"), Decimal(5)))),
            str(trade.get("invalidation") or Idea.invalidation)[:1600],
        ))
    return ideas[:6]


def signal_confidence(
    payload: dict, evidence: EventEvidence, idea: Idea, benchmark_move: Decimal | None,
    *, rules_only: bool = False, flatten: bool = False,
) -> Decimal:
    aligned = benchmark_move is None or (benchmark_move <= 0 if idea.short else benchmark_move >= 0)
    quality = (
        Decimal(".25") + Decimal(".20") * evidence.novelty + Decimal(".15") * evidence.relevance
        + Decimal(".25") * idea.weight + (Decimal(".15") if evidence.substantive else ZERO)
    )
    confidence = quality - (ZERO if aligned or flatten else Decimal(".08"))
    if not rules_only and not flatten:
        strategy = payload.get("strategy") or {}
        confidence = (confidence * Decimal(".85") + Decimal(".15") * fraction(
            strategy.get("implementation_probability", quality)
        ) - Decimal(".12") * fraction(strategy.get("rhetoric_probability", 0)))
    return fraction(confidence)


def decide(
    *, account_id: str, version: str, payload: dict, evidence: EventEvidence, idea: Idea,
    observed: datetime, quote, equity: Decimal, leverage: Decimal, size: Decimal, min_confidence: Decimal,
    benchmark_move: Decimal | None, conservative: bool, rules_only: bool = False, flatten: bool = False,
    block_chase_risk: bool = True,
) -> Decision:
    flag = next((s for s in payload.get("quant", {}).get("signals", []) if s.get("ticker") == idea.symbol), {})
    bid, ask = decimal(quote.bid), decimal(quote.ask)
    price = bid if idea.short else ask
    mid = (bid + ask) / 2
    spread = (ask - bid) / mid
    confidence = signal_confidence(payload, evidence, idea, benchmark_move, rules_only=rules_only, flatten=flatten)
    catalyst = fraction(idea.weight * (ONE if evidence.substantive else Decimal(".55")))
    horizon = idea.horizon
    measured_net, _, _ = proposal_net(
        payload, idea.symbol, horizon, "short" if idea.short else "long", float(spread), observed_at=observed,
    )
    expected = decimal(measured_net) if measured_net is not None and not flatten else None
    reasons = []
    if not flatten:
        if confidence < min_confidence:
            reasons.append("confidence_below_threshold")
        if spread > (Decimal(".006") if conservative else Decimal(".015")):
            reasons.append("wide_live_spread")
        if block_chase_risk and "CHASE_RISK" in flag.get("flags", []):
            reasons.append("price_in")
    quantity = (equity * size * leverage / price).quantize(QUANTITY_STEP, rounding=ROUND_DOWN)
    if quantity <= 0 and not flatten:
        reasons.append("size_below_minimum")
    action = "exit" if flatten else "open_short" if idea.short else "open_long"
    if reasons:
        action = "skip"
    title = str(payload.get("title", ""))[:500]
    return Decision(
        id=decision_id(account_id, evidence.event_id, idea.symbol), account_id=account_id, event_id=evidence.event_id,
        event_type=classify(title, evidence), source_urls=evidence.source_urls,
        published_at=evidence.published_at, first_seen_at=evidence.first_seen_at, parsed_at=evidence.parsed_at,
        inferred_at=evidence.inferred_at, decided_at=observed, symbol=idea.symbol, action=action, leverage=leverage,
        confidence=fraction(confidence), catalyst_strength=catalyst, expected_horizon=horizon,
        expected_return=expected, invalidation_conditions=[idea.invalidation],
        structured_invalidation=["stop_loss", "holding_deadline", "verified_policy_reversal"],
        entry_conditions=[f"{quote.feed} real-time bid/ask", f"observed spread {spread:.4%}",
                          f"SPY/QQQ trend {benchmark_move if benchmark_move is not None else 'unavailable'}"],
        exit_conditions=[f"{idea.stop_loss_pct}% stop at available market quote", f"Trading horizon {horizon}",
                         "Policy reversal invalidates the position"],
        position_size=quantity if action != "skip" else ZERO,
        decision_reason=", ".join(reasons) if reasons else "Policy evidence, mapped exposure and execution checks.",
        strategy_version=version, sector=idea.sector, stop_loss_pct=idea.stop_loss_pct, price_hint=price,
        title=title,
    )
