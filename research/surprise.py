"""Point-in-time policy surprise, observable market frictions and empirical return estimates."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

EvidenceKind = Literal["observable", "llm_estimate", "rule_proxy", "unknown"]
ReturnKind = Literal["matched_realized_returns", "event_study_car", "llm_estimate", "rule_proxy"]
_UNITS = {
    "%": ("ratio", 0.01),
    "percent": ("ratio", 0.01),
    "pct": ("ratio", 0.01),
    "percentage points": ("ratio", 0.01),
    "pp": ("ratio", 0.01),
    "basis points": ("ratio", 0.0001),
    "bps": ("ratio", 0.0001),
    "bp": ("ratio", 0.0001),
    "ratio": ("ratio", 1),
    "fraction": ("ratio", 1),
    "usd": ("USD", 1),
    "usd million": ("USD", 1_000_000),
    "usd billion": ("USD", 1_000_000_000),
    "cny": ("CNY", 1),
    "cny million": ("CNY", 1_000_000),
    "cny billion": ("CNY", 1_000_000_000),
    "day": ("days", 1),
    "days": ("days", 1),
    "hours": ("days", 1 / 24),
    "count": ("count", 1),
    "shares": ("shares", 1),
}
_NUMBER = re.compile(r"^([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)?(?:\.\d+)?)(?:\s*(%|bp|bps|pp))?$", re.IGNORECASE)


def _time(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Research timestamps must include a timezone")
    return value.astimezone(UTC)


def _is_finite(value: float | None) -> bool:
    return value is not None and math.isfinite(value)


@dataclass(frozen=True, slots=True)
class NormalizedValue:
    value: float
    unit: str

    def __post_init__(self) -> None:
        if not math.isfinite(self.value) or not self.unit:
            raise ValueError("Normalized values must be finite and have a unit")


def normalize_number(value: object, unit: str | None = None) -> NormalizedValue | None:
    """Normalize an explicitly specified scalar. Ambiguous or ranged text stays unknown."""
    if value is None or isinstance(value, bool):
        return None
    selected = (unit or "").strip().casefold()
    if isinstance(value, str):
        match = _NUMBER.fullmatch(value.strip())
        if not match or not match.group(1):
            return None
        suffix = (match.group(2) or "").casefold()
        if suffix:
            if selected and _UNITS.get(selected) != _UNITS.get(suffix):
                return None
            selected = suffix
        value = match.group(1).replace(",", "")
    dimension = _UNITS.get(selected)
    if dimension is None:
        return None
    try:
        canonical, multiplier = dimension
        normalized = float(value) * multiplier
    except (TypeError, ValueError, OverflowError):
        return None
    return NormalizedValue(normalized, canonical) if math.isfinite(normalized) else None


@dataclass(frozen=True, slots=True)
class Evidence:
    kind: EvidenceKind
    metric: str
    value: NormalizedValue | None
    observed_at: datetime
    available_at: datetime
    source: str
    source_url: str | None = None
    version: str | None = None
    explanation: str = ""

    def __post_init__(self) -> None:
        observed, available = _time(self.observed_at), _time(self.available_at)
        if observed > available or not self.metric or not self.source:
            raise ValueError("Surprise evidence needs chronological provenance, a metric and a source")
        if self.kind not in {"observable", "llm_estimate", "rule_proxy", "unknown"}:
            raise ValueError("Unexpected surprise evidence kind")
        if self.kind == "unknown" and self.value is not None:
            raise ValueError("Unknown evidence cannot supply a numeric policy value")
        if self.kind == "llm_estimate" and not self.version:
            raise ValueError("LLM expectations require a model version")
        object.__setattr__(self, "observed_at", observed)
        object.__setattr__(self, "available_at", available)


@dataclass(frozen=True, slots=True)
class ReturnWindow:
    start_at: datetime
    end_at: datetime
    available_at: datetime
    asset_return: float | None
    benchmark_return: float | None
    source: str

    def __post_init__(self) -> None:
        start, end, available = _time(self.start_at), _time(self.end_at), _time(self.available_at)
        if not start < end <= available or not self.source:
            raise ValueError("Market return windows require ordered timestamps and a source")
        for value in (self.asset_return, self.benchmark_return):
            if value is not None and (not math.isfinite(value) or value < -1):
                raise ValueError("Expected a finite simple return")
        object.__setattr__(self, "start_at", start)
        object.__setattr__(self, "end_at", end)
        object.__setattr__(self, "available_at", available)

    @property
    def abnormal(self) -> float | None:
        if self.asset_return is not None and self.benchmark_return is not None:
            return self.asset_return - self.benchmark_return
        return None


@dataclass(frozen=True, slots=True)
class BookObservation:
    timestamp: datetime
    available_at: datetime
    bid: float
    ask: float
    bid_size: float
    ask_size: float
    source: str
    realtime: bool

    def __post_init__(self) -> None:
        stamp, available = _time(self.timestamp), _time(self.available_at)
        if stamp > available or not self.source:
            raise ValueError("Quote availability cannot precede the exchange timestamp")
        for value in (self.bid, self.ask, self.bid_size, self.ask_size):
            if not math.isfinite(value) or value < 0:
                raise ValueError("Quote prices and sizes must be finite and nonnegative")
        object.__setattr__(self, "timestamp", stamp)
        object.__setattr__(self, "available_at", available)


@dataclass(frozen=True, slots=True)
class MarketContext:
    pre_event: ReturnWindow | None = None
    reaction: ReturnWindow | None = None
    opening_gap: ReturnWindow | None = None
    quote: BookObservation | None = None
    direction: Literal["long", "short"] | None = None


@dataclass(frozen=True, slots=True)
class MarketAssessment:
    pre_event: ReturnWindow | None
    reaction: ReturnWindow | None
    opening_gap: ReturnWindow | None
    quote: BookObservation | None
    direction: Literal["long", "short"] | None
    quote_age_seconds: float | None
    spread_bps: float | None
    depth: float | None
    liquidity: Literal["ready", "poor", "stale", "unavailable"]
    price_in: Literal["elevated", "below_threshold", "unknown"]
    flags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ExecutionCosts:
    available_at: datetime
    source: str
    spread: float | None = None
    slippage: float | None = None
    commission: float | None = None
    financing: float | None = None
    borrow: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "available_at", _time(self.available_at))
        if not self.source:
            raise ValueError("A cost source is required")
        components = (self.spread, self.slippage, self.commission, self.financing, self.borrow)
        if any(value is not None and (not math.isfinite(value) or value < 0) for value in components):
            raise ValueError("Round-trip cost fractions must be finite and nonnegative")

    @property
    def total(self) -> float | None:
        values = (self.spread, self.slippage, self.commission, self.financing, self.borrow)
        return math.fsum(values) if all(value is not None for value in values) else None


@dataclass(frozen=True, slots=True)
class EmpiricalReturn:
    kind: ReturnKind
    cutoff: datetime
    gross_mean: float | None
    effective_clusters: float
    observations: int
    source: str
    horizon: str
    regime: str
    direction: Literal["long", "short"]
    confidence_low: float | None = None
    confidence_high: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cutoff", _time(self.cutoff))
        if (
            not self.source
            or not self.horizon
            or not self.regime
            or self.direction not in {"long", "short"}
            or not math.isfinite(self.effective_clusters)
            or not 0 <= self.effective_clusters <= self.observations
            or self.kind not in {"matched_realized_returns", "event_study_car", "llm_estimate", "rule_proxy"}
        ):
            raise ValueError("Expected-return evidence needs valid sample provenance")
        if any(
            value is not None and not math.isfinite(value)
            for value in (
                self.gross_mean,
                self.confidence_low,
                self.confidence_high,
            )
        ):
            raise ValueError("Expected-return evidence must be finite")
        if (
            self.confidence_low is not None
            and self.confidence_high is not None
            and self.confidence_low > self.confidence_high
        ):
            raise ValueError("Return confidence limits are in the wrong order")


@dataclass(frozen=True, slots=True)
class AllocationScores:
    catalyst: float | None
    execution: float | None
    empirical_edge: float | None


@dataclass(frozen=True, slots=True)
class SurpriseReport:
    event_at: datetime
    as_of: datetime
    prior: Evidence | None
    actual: Evidence | None
    scale: Evidence | None
    difference: NormalizedValue | None
    standardized_surprise: float | None
    evidence_quality: Literal["observed", "estimated", "proxy", "unknown"]
    market: MarketAssessment
    empirical: EmpiricalReturn | None
    costs: ExecutionCosts | None
    expected_net: float | None
    expected_net_interval: tuple[float, float] | None
    scores: AllocationScores
    reasons: tuple[str, ...]


def _market(
    context: MarketContext,
    event_at: datetime,
    now: datetime,
    *,
    max_quote_age: timedelta,
    max_spread_bps: float,
    minimum_depth: float,
    price_in_cutoff: float,
    gap_cutoff: float,
) -> MarketAssessment:
    pre, reaction, gap, quote = context.pre_event, context.reaction, context.opening_gap, context.quote
    pre = pre if pre and pre.end_at <= pre.available_at < event_at else None
    reaction = (
        reaction
        if reaction and reaction.start_at <= event_at <= reaction.end_at <= reaction.available_at <= now
        else None
    )
    gap = gap if gap and gap.available_at <= now else None
    quote = quote if quote and quote.available_at <= now else None
    flags = []
    direction = 1 if context.direction == "long" else -1 if context.direction == "short" else None
    directional = [
        direction * window.abnormal
        for window in (pre, reaction)
        if direction is not None and window is not None and window.abnormal is not None
    ]
    price_in = "unknown"
    if directional:
        price_in = "elevated" if max(directional) >= price_in_cutoff else "below_threshold"
        if price_in == "elevated":
            flags.append("PRICE_IN_RISK")
    if gap and gap.asset_return is not None and abs(gap.asset_return) >= gap_cutoff:
        flags.append("GAP_RISK")
    age = (now - quote.timestamp).total_seconds() if quote else None
    depth = min(quote.bid_size, quote.ask_size) if quote else None
    spread = (
        20_000 * (quote.ask - quote.bid) / (quote.ask + quote.bid)
        if quote and 0 < quote.bid <= quote.ask
        else None
    )
    if not quote or not quote.realtime or spread is None:
        liquidity = "unavailable"
        flags.append("NO_ACTIONABLE_QUOTE")
    elif age is not None and age > max_quote_age.total_seconds():
        liquidity = "stale"
        flags.append("STALE_QUOTE")
    else:
        if spread > max_spread_bps:
            flags.append("WIDE_SPREAD")
        if depth is not None and depth < minimum_depth:
            flags.append("LOW_DISPLAYED_DEPTH")
        liquidity = "poor" if spread > max_spread_bps or depth < minimum_depth else "ready"
    return MarketAssessment(
        pre, reaction, gap, quote, context.direction, age, spread, depth, liquidity, price_in, tuple(flags)
    )


def analyze_surprise(
    *,
    event_at: datetime | str,
    as_of: datetime | str,
    prior: Evidence | None = None,
    actual: Evidence | None = None,
    scale: Evidence | None = None,
    market: MarketContext | None = None,
    empirical: EmpiricalReturn | None = None,
    costs: ExecutionCosts | None = None,
    horizon: str | None = None,
    regime: str | None = None,
    max_quote_age: timedelta = timedelta(seconds=3),
    max_spread_bps: float = 20,
    minimum_depth: float = 1,
    price_in_cutoff: float = 0.01,
    gap_cutoff: float = 0.02,
    min_effective_clusters: float = 5,
    edge_scale: float = 0.01,
) -> SurpriseReport:
    event, cutoff = _time(event_at), _time(as_of)
    if (
        cutoff < event
        or max_quote_age <= timedelta(0)
        or any(
            not math.isfinite(value) or value <= 0
            for value in (
                max_spread_bps,
                minimum_depth,
                price_in_cutoff,
                gap_cutoff,
                min_effective_clusters,
                edge_scale,
            )
        )
    ):
        raise ValueError("Invalid surprise cutoff or research thresholds")
    reasons = []
    if prior and prior.available_at >= event:
        reasons.append("prior_not_known_before_event")
        prior = None
    if actual and not event <= actual.available_at <= cutoff:
        reasons.append("posterior_not_available_at_cutoff")
        actual = None
    if scale and (scale.available_at >= event or scale.kind != "observable"):
        reasons.append("scale_requires_observable_pre_event_evidence")
        scale = None
    confidence = "unknown"
    difference = None
    standardized = None
    if prior and actual and prior.value is not None and actual.value is not None:
        if prior.metric == actual.metric and prior.value.unit == actual.value.unit:
            delta = actual.value.value - prior.value.value
            if math.isfinite(delta):
                difference = NormalizedValue(delta, actual.value.unit)
                kinds = {prior.kind, actual.kind}
                confidence = (
                    "proxy"
                    if "rule_proxy" in kinds
                    else "estimated"
                    if "llm_estimate" in kinds
                    else "observed"
                )
                if (
                    scale
                    and scale.metric == actual.metric
                    and scale.value
                    and scale.value.unit == difference.unit
                    and scale.value.value > 0
                ):
                    standardized = delta / scale.value.value
                    if not math.isfinite(standardized):
                        standardized = None
        else:
            reasons.append("policy_metric_or_unit_mismatch")

    assessment = _market(
        market or MarketContext(),
        event,
        cutoff,
        max_quote_age=max_quote_age,
        max_spread_bps=max_spread_bps,
        minimum_depth=minimum_depth,
        price_in_cutoff=price_in_cutoff,
        gap_cutoff=gap_cutoff,
    )
    if empirical and empirical.cutoff >= event:
        empirical = None
        reasons.append("empirical_sample_not_frozen_before_event")
    if costs and costs.available_at > cutoff:
        costs = None
        reasons.append("costs_not_available_at_cutoff")
    net = None
    interval = None
    if empirical:
        matched = (
            (not horizon or empirical.horizon == horizon)
            and (not regime or empirical.regime == regime)
            and (assessment.direction is None or empirical.direction == assessment.direction)
        )
        if empirical.kind != "matched_realized_returns" or not matched:
            reasons.append("expected_net_requires_matched_realized_returns")
        elif empirical.effective_clusters < min_effective_clusters or empirical.gross_mean is None:
            reasons.append("insufficient_independent_return_evidence")
        elif costs is None or costs.total is None:
            reasons.append("incomplete_round_trip_costs")
        else:
            total = costs.total
            net = empirical.gross_mean - total
            if empirical.confidence_low is not None and empirical.confidence_high is not None:
                interval = (empirical.confidence_low - total, empirical.confidence_high - total)

    catalyst_score = abs(standardized) / (1 + abs(standardized)) if standardized is not None else None
    execution_score = (
        1 - assessment.spread_bps / max_spread_bps
        if assessment.liquidity == "ready"
        else 0.0
        if assessment.liquidity in {"poor", "stale"}
        else None
    )
    edge_score = net / (edge_scale + abs(net)) if net is not None else None
    return SurpriseReport(
        event,
        cutoff,
        prior,
        actual,
        scale,
        difference,
        standardized,
        confidence,
        assessment,
        empirical,
        costs,
        net,
        interval,
        AllocationScores(catalyst_score, execution_score, edge_score),
        tuple(reasons),
    )


def validated_net(
    record: dict,
    *,
    event_at: datetime | str,
    as_of: datetime | str,
    horizon: str,
    direction: Literal["long", "short"],
    spread: float,
) -> tuple[float | None, int, float | None]:
    """Recheck a serialized surprise observation against the executor's actual cutoff."""
    try:
        event, cutoff = _time(event_at), _time(as_of)
        if not event == _time(record["event_at"]) <= _time(record["as_of"]) <= cutoff:
            return None, 0, None
        empirical = EmpiricalReturn(**record["empirical"])
        costs = ExecutionCosts(**record["costs"])
        if not math.isfinite(spread) or spread < 0 or costs.spread is None:
            return None, 0, None
        costs = ExecutionCosts(
            costs.available_at,
            costs.source,
            max(costs.spread, spread),
            costs.slippage,
            costs.commission,
            costs.financing,
            costs.borrow,
        )
        report = analyze_surprise(
            event_at=event,
            as_of=cutoff,
            empirical=empirical,
            costs=costs,
            horizon=horizon,
            regime="unclassified",
            market=MarketContext(direction=direction),
        )
    except (TypeError, ValueError, KeyError):
        return None, 0, None
    if report.expected_net is None:
        return None, 0, None
    volatility = record.get("return_volatility")
    volatility = (
        float(volatility)
        if isinstance(volatility, (float, int)) and math.isfinite(volatility) and volatility > 0
        else None
    )
    return report.expected_net, int(empirical.effective_clusters), volatility


def proposal_net(
    payload: dict,
    symbol: str,
    horizon: str,
    direction: Literal["long", "short"],
    spread: float,
    *,
    observed_at: datetime | str | None = None,
) -> tuple[float | None, int, float | None]:
    source = payload.get("execution_event") or {}
    research = payload.get("research_surprise") or {}
    records = research.get(symbol) or {}
    record = records.get(horizon)
    event_at = source.get("published_at") or payload.get("published_at")
    decision_cutoff = observed_at or payload.get("issued_at") or source.get("inferred_at")
    if not record or not event_at or not decision_cutoff:
        return None, 0, None
    return validated_net(
        record,
        event_at=event_at,
        as_of=decision_cutoff,
        horizon=horizon,
        direction=direction,
        spread=spread,
    )
