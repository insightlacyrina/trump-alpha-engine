"""Point-in-time event returns and clustered aggregate inference."""

from __future__ import annotations

import math
import random
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

DEFAULT_WINDOW = (0, 12)
DEFAULT_ESTIMATION = (-78, -6)


def _aware(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Event studies require timezone-aware timestamps")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class StudyBar:
    symbol: str
    timestamp: datetime
    available_at: datetime
    close: float

    def __post_init__(self) -> None:
        timestamp, available = _aware(self.timestamp), _aware(self.available_at)
        close = float(self.close)
        if timestamp > available or not self.symbol or not math.isfinite(close) or close <= 0:
            raise ValueError("Bar close and availability must be valid")
        object.__setattr__(self, "timestamp", timestamp)
        object.__setattr__(self, "available_at", available)
        object.__setattr__(self, "symbol", self.symbol.upper())
        object.__setattr__(self, "close", close)


@dataclass(frozen=True, slots=True)
class ModelFit:
    intercept: float
    betas: dict[str, float]
    observations: int
    trained_through: datetime


@dataclass(frozen=True, slots=True)
class EventPoint:
    relative_bar: int
    timestamp: datetime | None
    target_return: float | None
    expected_return: float | None
    abnormal_return: float | None
    car_to_date: float | None
    bhar_to_date: float | None


@dataclass(frozen=True, slots=True)
class MethodStudy:
    factors: tuple[str, ...]
    points: tuple[EventPoint, ...]
    car: float | None
    bhar: float | None
    complete: bool
    fit: ModelFit | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class EventStudy:
    symbol: str
    benchmark: str
    event_at: datetime
    as_of: datetime
    baseline_at: datetime | None
    window: tuple[int, int]
    estimation: tuple[int, int]
    methods: dict[str, MethodStudy]


@dataclass(frozen=True, slots=True)
class _ReturnRow:
    offset: int
    timestamp: datetime | None
    returns: dict[str, float]


def _bars_as_of(
    bars: Iterable[StudyBar | Mapping],
    symbols: set[str],
    event: datetime,
    as_of: datetime,
) -> tuple[dict[tuple[str, datetime], StudyBar], dict[tuple[str, datetime], StudyBar]]:
    pre: dict[tuple[str, datetime], StudyBar] = {}
    measured: dict[tuple[str, datetime], StudyBar] = {}
    for raw in bars:
        bar = (
            raw
            if isinstance(raw, StudyBar)
            else StudyBar(
                raw["symbol"],
                raw["timestamp"],
                raw["available_at"],
                raw["close"],
            )
        )
        if bar.symbol not in symbols or bar.available_at > as_of:
            continue
        if bar.timestamp < event:
            if bar.available_at >= event:
                continue
            records = pre
        else:
            records = measured
        key = (bar.symbol, bar.timestamp)
        prior = records.get(key)
        if prior and prior.available_at == bar.available_at and prior.close != bar.close:
            raise ValueError("Conflicting close for the same bar vintage")
        if prior is None or prior.available_at < bar.available_at:
            records[key] = bar
    return pre, pre | measured


def _changes(
    offsets: range,
    grid: Sequence[datetime],
    anchor: int,
    symbols: set[str],
    bars: dict[tuple[str, datetime], StudyBar],
) -> list[_ReturnRow]:
    rows = []
    for offset in offsets:
        index = anchor + offset
        at = grid[index] if 0 <= index < len(grid) else None
        returns = {}
        if at is not None and index > 0:
            preceding = grid[index - 1]
            for symbol in symbols:
                first, last = bars.get((symbol, preceding)), bars.get((symbol, at))
                if first is not None and last is not None:
                    change = last.close / first.close - 1
                    if math.isfinite(change):
                        returns[symbol] = change
        rows.append(_ReturnRow(offset, at, returns))
    return rows


def _market_fit(rows: list[_ReturnRow], symbol: str, benchmark: str, minimum: int) -> ModelFit | None:
    sample = [row for row in rows if {symbol, benchmark} <= row.returns.keys()]
    if len(sample) < minimum:
        return None
    xs = [row.returns[benchmark] for row in sample]
    ys = [row.returns[symbol] for row in sample]
    x_mean, y_mean = math.fsum(xs) / len(xs), math.fsum(ys) / len(ys)
    variance = math.fsum((x - x_mean) ** 2 for x in xs)
    if variance <= 1e-24:
        return None
    beta = math.fsum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys, strict=True)) / variance
    through = sample[-1].timestamp
    assert through is not None
    return ModelFit(y_mean - beta * x_mean, {benchmark: beta}, len(sample), through)


def _solve_spd(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Solve a small positive-definite system with Cholesky and substitution."""
    size = len(rhs)
    lower = [[0.0] * size for _ in rhs]
    for i in range(size):
        for j in range(i + 1):
            delta = matrix[i][j] - math.fsum(lower[i][k] * lower[j][k] for k in range(j))
            lower[i][j] = math.sqrt(delta) if i == j else delta / lower[j][j]
    interim = [0.0] * size
    for i in range(size):
        interim[i] = (rhs[i] - math.fsum(lower[i][j] * interim[j] for j in range(i))) / lower[i][i]
    answer = [0.0] * size
    for i in reversed(range(size)):
        answer[i] = (interim[i] - math.fsum(lower[j][i] * answer[j] for j in range(i + 1, size))) / lower[i][
            i
        ]
    return answer


def _ridge_fit(
    rows: list[_ReturnRow],
    symbol: str,
    factors: tuple[str, ...],
    minimum: int,
    penalty: float,
) -> ModelFit | None:
    instruments = {symbol, *factors}
    sample = [row for row in rows if instruments <= row.returns.keys()]
    count = len(sample)
    if count < max(minimum, len(factors) + 2):
        return None
    target = [row.returns[symbol] for row in sample]
    target_mean = math.fsum(target) / count
    values = [[row.returns[factor] for row in sample] for factor in factors]
    means = [math.fsum(column) / count for column in values]
    centered = [[value - mean for value in column] for column, mean in zip(values, means, strict=True)]
    scales = [math.sqrt(math.fsum(value * value for value in column) / count) for column in centered]
    normalized = [
        [value / scale for value in column] if scale > 1e-12 else [0.0] * count
        for column, scale in zip(centered, scales, strict=True)
    ]
    matrix = [
        [
            math.fsum(a * b for a, b in zip(first, second, strict=True)) / count + (penalty if i == j else 0)
            for j, second in enumerate(normalized)
        ]
        for i, first in enumerate(normalized)
    ]
    rhs = [
        math.fsum(x * (y - target_mean) for x, y in zip(column, target, strict=True)) / count
        for column in normalized
    ]
    coefficients = _solve_spd(matrix, rhs)
    betas = [
        value / scale if scale > 1e-12 else 0.0 for value, scale in zip(coefficients, scales, strict=True)
    ]
    through = sample[-1].timestamp
    assert through is not None
    return ModelFit(
        target_mean - math.fsum(value * mean for value, mean in zip(betas, means, strict=True)),
        dict(zip(factors, betas, strict=True)),
        count,
        through,
    )


def _path(
    rows: list[_ReturnRow],
    symbol: str,
    factors: tuple[str, ...],
    fit: ModelFit | None,
    *,
    requires_fit: bool = False,
) -> MethodStudy:
    points = []
    car = 0.0
    actual_wealth, reference_wealth = 1.0, 1.0
    complete = True
    can_compound = True
    model_missing = requires_fit and fit is None
    for row in rows:
        actual = row.returns.get(symbol)
        expected = None
        if not model_missing and set(factors) <= row.returns.keys():
            expected = (
                row.returns[factors[0]]
                if fit is None
                else fit.intercept
                + math.fsum(beta * row.returns[factor] for factor, beta in fit.betas.items())
            )
        abnormal = actual - expected if actual is not None and expected is not None else None
        complete = complete and abnormal is not None
        can_compound = can_compound and expected is not None and expected > -1
        if complete:
            car += abnormal
            if can_compound:
                actual_wealth *= 1 + actual
                reference_wealth *= 1 + expected
        points.append(
            EventPoint(
                row.offset,
                row.timestamp,
                actual,
                expected,
                abnormal,
                car if complete else None,
                actual_wealth - reference_wealth if complete and can_compound else None,
            )
        )
    reason = (
        "insufficient_pre_event_fit"
        if model_missing
        else (
            "unavailable_event_window"
            if not complete
            else "invalid_expected_compounding"
            if not can_compound
            else None
        )
    )
    return MethodStudy(
        factors,
        tuple(points),
        car if complete else None,
        actual_wealth - reference_wealth if complete and can_compound else None,
        complete,
        fit,
        reason,
    )


def event_study(
    bars: Iterable[StudyBar | Mapping],
    *,
    symbol: str,
    event_at: datetime | str,
    as_of: datetime | str,
    benchmark: str = "SPY",
    sector: str | None = None,
    factors: Sequence[str] = (),
    window: tuple[int, int] = DEFAULT_WINDOW,
    estimation: tuple[int, int] = DEFAULT_ESTIMATION,
    min_observations: int = 20,
    ridge_penalty: float = 1e-3,
    timeline: Iterable[datetime | str] | None = None,
) -> EventStudy:
    """Measure returns relative to the first scheduled bar closing at or after an event.

    The reference grid represents bar closings. Without a supplied schedule, it
    uses the available benchmark observations. No bar is forward-filled. Earlier
    observations and model fits use the frozen pre-event vintage. Later
    observations can use revisions known at the explicit research cutoff.
    """
    event, cutoff = _aware(event_at), _aware(as_of)
    if cutoff < event or not window[0] <= window[1] or not estimation[0] <= estimation[1] < 0:
        raise ValueError("Invalid research cutoff, return window, or pre-event estimation window")
    if (
        type(min_observations) is not int
        or min_observations < 3
        or not math.isfinite(ridge_penalty)
        or ridge_penalty <= 0
    ):
        raise ValueError("Use at least three estimation rows and a positive finite ridge penalty")
    symbol, benchmark = symbol.upper(), benchmark.upper()
    sector = sector.upper() if sector else None
    style = tuple(
        dict.fromkeys([benchmark, *([sector] if sector else []), *(factor.upper() for factor in factors)])
    )
    instruments = {benchmark, *style, *([sector] if sector else [])}
    if not symbol or not benchmark or symbol in instruments or len(style) > 8:
        raise ValueError(
            "Benchmark and factors must be distinct from the target, with at most eight ridge factors"
        )
    symbols = instruments | {symbol}
    pre, measured = _bars_as_of(bars, symbols, event, cutoff)
    grid = sorted(
        set(
            (_aware(stamp) for stamp in timeline)
            if timeline is not None
            else (stamp for ticker, stamp in measured if ticker == benchmark)
        )
    )
    anchor = bisect_left(grid, event)
    baseline = grid[anchor - 1] if anchor > 0 else None
    model_rows = _changes(range(estimation[0], estimation[1] + 1), grid, anchor, symbols, pre)
    path_rows = _changes(range(window[0], window[1] + 1), grid, anchor, symbols, measured)
    market = _market_fit(model_rows, symbol, benchmark, min_observations)
    methods = {
        "market_adjusted": _path(path_rows, symbol, (benchmark,), None),
        "market_model": _path(path_rows, symbol, (benchmark,), market, requires_fit=True),
    }
    if sector:
        methods["sector_adjusted"] = _path(path_rows, symbol, (sector,), None)
    if len(style) > 1:
        multi = _ridge_fit(model_rows, symbol, style, min_observations, ridge_penalty)
        methods["ridge"] = _path(path_rows, symbol, style, multi, requires_fit=True)
    return EventStudy(symbol, benchmark, event, cutoff, baseline, window, estimation, methods)


@dataclass(frozen=True, slots=True)
class ClusterObservation:
    cluster: str
    value: float


@dataclass(frozen=True, slots=True)
class ClusteredEstimate:
    mean: float | None
    observations: int
    clusters: int
    effective_clusters: float
    standard_error: float | None
    confidence_low: float | None
    confidence_high: float | None
    p_value: float | None
    resamples: int


def _quantile(ordered: list[float], probability: float) -> float:
    location = probability * (len(ordered) - 1)
    before = math.floor(location)
    after = math.ceil(location)
    return ordered[before] + (ordered[after] - ordered[before]) * (location - before)


def clustered_mean(
    observations: Iterable[ClusterObservation],
    *,
    resamples: int = 1999,
    confidence: float = 0.95,
    seed: int = 0,
) -> ClusteredEstimate:
    """Estimate an event-weighted mean and resample whole, independent clusters."""
    if not 0 < confidence < 1 or resamples < 1:
        raise ValueError("Confidence must be between zero and one and resamples must be positive")
    groups: dict[str, list[float]] = defaultdict(list)
    for row in observations:
        if not row.cluster or not math.isfinite(row.value):
            raise ValueError("Cluster identifiers and finite study values are required")
        groups[row.cluster].append(row.value)
    summary = [(math.fsum(groups[key]), len(groups[key])) for key in sorted(groups)]
    groups_count = len(summary)
    total_size = sum(size for _, size in summary)
    if not groups_count:
        return ClusteredEstimate(None, 0, 0, 0.0, None, None, None, None, 0)
    mean = math.fsum(total for total, _ in summary) / total_size
    effective_clusters = total_size**2 / sum(size**2 for _, size in summary)
    if groups_count < 2:
        return ClusteredEstimate(
            mean, total_size, groups_count, effective_clusters, None, None, None, None, 0
        )
    variance = (
        groups_count
        / (groups_count - 1)
        * math.fsum((total - size * mean) ** 2 for total, size in summary)
        / total_size**2
    )
    rng = random.Random(seed)
    bootstrap = []
    beyond_zero = 0
    for _ in range(resamples):
        selected = rng.choices(summary, k=groups_count)
        replicate = math.fsum(total for total, _ in selected) / sum(size for _, size in selected)
        bootstrap.append(replicate)
        beyond_zero += abs(replicate - mean) >= abs(mean)
    bootstrap.sort()
    tail = (1 - confidence) / 2
    return ClusteredEstimate(
        mean,
        total_size,
        groups_count,
        effective_clusters,
        math.sqrt(variance),
        _quantile(bootstrap, tail),
        _quantile(bootstrap, 1 - tail),
        (1 + beyond_zero) / (resamples + 1),
        resamples,
    )


def bh_fdr(p_values: Iterable[float | None]) -> list[float | None]:
    """Benjamini–Hochberg adjusted p-values in input order; None remains untested."""
    results: list[float | None] = []
    indexed = []
    for index, value in enumerate(p_values):
        results.append(None)
        if value is not None:
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("Expected finite p-values between zero and one")
            indexed.append((value, index))
    indexed.sort()
    size = len(indexed)
    running = 1.0
    for rank in range(size, 0, -1):
        value, index = indexed[rank - 1]
        running = min(running, value * size / rank)
        results[index] = running
    return results
