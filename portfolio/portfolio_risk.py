from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import numpy as np

from quant.calendar import utc

if TYPE_CHECKING:
    from research.pit import PointInTimeStore

METHOD = "point_in_time_ewma_own_variance_diagonal_shrinkage_v1"
Z95 = 1.959963984540054


@dataclass(frozen=True, slots=True)
class ReturnObservation:
    symbol: str
    period_end: datetime
    available_at: datetime
    value: float
    source: str
    data_version: str

    def __post_init__(self) -> None:
        stamp, known = utc(self.period_end), utc(self.available_at)
        value = float(self.value)
        if (
            not self.symbol
            or not self.source
            or not self.data_version
            or stamp > known
            or not math.isfinite(value)
        ):
            raise ValueError("Returns require finite values, provenance and chronological availability")
        object.__setattr__(self, "period_end", stamp)
        object.__setattr__(self, "available_at", known)
        object.__setattr__(self, "value", value)


@dataclass(frozen=True, slots=True)
class Interval:
    estimate: float
    standard_error: float
    ci95: tuple[float, float]


@dataclass(frozen=True, slots=True)
class RiskEstimate:
    status: str
    as_of: datetime
    risk_scale: Decimal
    observations: int
    effective_samples: float | None
    gross_exposure: float
    net_exposure: float
    symbol_hhi: float | None
    sector_hhi: float | None
    sectors: dict[str, float]
    reasons: tuple[str, ...] = ()
    covariance: dict[str, dict[str, float]] = field(default_factory=dict)
    volatility: Interval | None = None
    marginal_volatility: dict[str, float] = field(default_factory=dict)
    component_volatility: dict[str, float] = field(default_factory=dict)
    beta: dict[str, dict[str, Interval]] = field(default_factory=dict)
    portfolio_beta: dict[str, Interval] = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {**asdict(self), "as_of": self.as_of.isoformat(), "risk_scale": str(self.risk_scale)}


def pit_observations(
    pit: PointInTimeStore,
    as_of: datetime,
    *,
    namespace: str = "risk.returns",
) -> tuple[ReturnObservation, ...]:
    """Read synchronized return rows keyed by symbol and period in the PIT archive."""
    return tuple(
        ReturnObservation(
            str(row.payload["symbol"]),
            utc(row.payload.get("period_end") or row.effective_at),
            row.available_at,
            row.payload["return"],
            row.availability.data_source,
            row.availability.data_version,
        )
        for row in pit.scan_as_of(namespace, as_of)
    )


def _interval(estimate: float, error: float, *, floor: float | None = None) -> Interval:
    low = estimate - Z95 * error
    return Interval(estimate, error, (max(low, floor) if floor is not None else low, estimate + Z95 * error))


def _sector(weights: Mapping[str, float], sectors: Mapping[str, str], gross: float) -> dict[str, float]:
    allocations: dict[str, float] = {}
    for name, weight in weights.items():
        key = sectors.get(name, "unclassified")
        allocations[key] = allocations.get(key, 0) + abs(weight) / gross
    return dict(sorted(allocations.items()))


def _inputs(
    observations: Iterable[ReturnObservation],
    names: tuple[str, ...],
    as_of: datetime,
    lookback: int,
) -> tuple[list[datetime], dict[str, dict[datetime, ReturnObservation]]]:
    known: dict[str, dict[datetime, ReturnObservation]] = {name: {} for name in names}
    for observation in observations:
        if observation.available_at > as_of or observation.symbol not in known:
            continue
        series = known[observation.symbol]
        old = series.get(observation.period_end)
        if old is None or old.available_at < observation.available_at:
            series[observation.period_end] = observation
        elif old.available_at == observation.available_at and old != observation:
            raise ValueError("Ambiguous same-availability return observation")
    aligned = set.intersection(*(set(series) for series in known.values()))
    return sorted(aligned)[-lookback:], known


def _provenance(
    times: list[datetime],
    rows: dict[str, dict[datetime, ReturnObservation]],
    *,
    factors: tuple[str, ...],
    lookback: int,
    half_life: float,
    shrinkage: float,
) -> dict:
    selected = [rows[symbol][stamp] for stamp in times for symbol in rows]
    encoded = json.dumps(
        [
            (
                item.symbol,
                item.period_end.isoformat(),
                item.available_at.isoformat(),
                item.value,
                item.source,
                item.data_version,
            )
            for item in selected
        ],
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return {
        "method": METHOD,
        "source_versions": sorted({(item.source, item.data_version) for item in selected}),
        "inputs_sha256": hashlib.sha256(encoded).hexdigest() if selected else None,
        "period_start": times[0].isoformat() if times else None,
        "period_end": times[-1].isoformat() if times else None,
        "latest_selected_availability": max(item.available_at for item in selected).isoformat()
        if selected
        else None,
        "lookback_sessions": lookback,
        "half_life_sessions": half_life,
        "shrinkage": shrinkage,
        "factors": factors,
        "covariance_units": "daily return fractions squared",
        "volatility_units": "annualized return fractions, sqrt(252)",
        "interval_method": "approximate normal, EWMA effective sample size",
    }


def estimate_risk(
    weights: Mapping[str, float | Decimal],
    observations: Iterable[ReturnObservation],
    as_of: datetime,
    *,
    factors: tuple[str, ...] = ("SPY",),
    sectors: Mapping[str, str] | None = None,
    lookback: int = 126,
    min_samples: int = 40,
    half_life: float = 20,
    shrinkage: float | Decimal = Decimal(".25"),
    fallback_scale: Decimal = Decimal(".5"),
    target_volatility: Decimal | None = None,
    max_age: timedelta = timedelta(days=7),
) -> RiskEstimate:
    """Fit observed daily returns using weights measured as signed USD exposure / USD equity."""
    shrink, half_life = float(shrinkage), float(half_life)
    fallback_scale = Decimal(str(fallback_scale))
    if (
        not 4 <= min_samples <= lookback
        or not math.isfinite(half_life)
        or half_life <= 0
        or not 0 <= shrink <= 1
        or not Decimal(0) <= fallback_scale <= Decimal(1)
        or max_age <= timedelta(0)
        or target_volatility is not None
        and target_volatility <= 0
    ):
        raise ValueError("Invalid risk estimation policy")
    as_of = utc(as_of)
    positions = {key: float(value) for key, value in sorted(weights.items()) if value != 0}
    if any(not key or not math.isfinite(value) for key, value in positions.items()):
        raise ValueError("Portfolio weights must be finite, named values")
    gross, net = sum(abs(value) for value in positions.values()), sum(positions.values())
    if not positions:
        return RiskEstimate("cash", as_of, Decimal(1), 0, None, 0, 0, None, None, {})
    exposures = _sector(positions, sectors or {}, gross)
    concentration = {
        "gross_exposure": gross,
        "net_exposure": net,
        "symbol_hhi": sum((weight / gross) ** 2 for weight in positions.values()),
        "sector_hhi": sum(weight**2 for weight in exposures.values()),
        "sectors": exposures,
    }
    factors = tuple(dict.fromkeys(factors))
    names = tuple(dict.fromkeys([*positions, *factors]))
    times, known = _inputs(observations, names, as_of, lookback)
    provenance = _provenance(
        times, known, factors=factors, lookback=lookback, half_life=half_life, shrinkage=shrink
    )
    provenance["position_weights"] = positions.copy()
    reasons = tuple(f"missing_history:{name}" for name, series in known.items() if not series)
    if reasons or len(times) < min_samples:
        return RiskEstimate(
            "limited",
            as_of,
            fallback_scale,
            len(times),
            None,
            reasons=reasons or ("insufficient_synchronized_history",),
            provenance=provenance,
            **concentration,
        )
    if as_of - times[-1] > max_age:
        return RiskEstimate(
            "limited",
            as_of,
            fallback_scale,
            len(times),
            None,
            reasons=("stale_synchronized_history",),
            provenance=provenance,
            **concentration,
        )

    data = np.array([[known[name][stamp].value for name in names] for stamp in times], dtype=np.float64)
    decay = np.exp2(np.arange(-(len(times) - 1), 1, dtype=np.float64) / half_life)
    decay /= decay.sum()
    effective = float(1 / (decay @ decay))
    if effective <= max(3, len(factors) + 2):
        return RiskEstimate(
            "limited",
            as_of,
            fallback_scale,
            len(times),
            effective,
            reasons=("insufficient_effective_history",),
            provenance=provenance,
            **concentration,
        )
    centered = data - decay @ data
    matrix = (centered.T * decay) @ centered / (1 - decay @ decay)
    assets = len(positions)
    empirical = matrix[:assets, :assets]
    shrunk = (1 - shrink) * empirical + shrink * np.diag(np.diag(empirical))
    portfolio = np.array(list(positions.values()), dtype=np.float64)
    covariance = {
        name: dict(zip(positions, map(float, shrunk[i]), strict=True)) for i, name in enumerate(positions)
    }
    daily_variance = max(float(portfolio @ shrunk @ portfolio), 0.0)
    annualized = math.sqrt(252 * daily_variance)
    if not math.isfinite(annualized) or daily_variance <= 0:
        return RiskEstimate(
            "limited",
            as_of,
            fallback_scale,
            len(times),
            effective,
            reasons=("degenerate_return_history",),
            provenance=provenance,
            **concentration,
        )
    vol = _interval(annualized, annualized / math.sqrt(2 * (effective - 1)), floor=0)
    marginal = shrunk @ portfolio * math.sqrt(252 / daily_variance)

    beta: dict[str, dict[str, Interval]] = {}
    portfolio_beta: dict[str, Interval] = {}
    if factors:
        indices = [names.index(name) for name in factors]
        factors_covariance = matrix[np.ix_(indices, indices)]
        if np.linalg.cond(factors_covariance) > 1e8 or not np.any(factors_covariance):
            reasons = ("factor_covariance_unidentified",)
        else:
            factor_data = centered[:, indices]
            responses = np.column_stack((centered[:, :assets], centered[:, :assets] @ portfolio))
            cross = (factor_data.T * decay) @ responses / (1 - decay @ decay)
            coefficients = np.linalg.solve(factors_covariance, cross)
            residual = responses - factor_data @ coefficients
            variances = decay @ (residual**2) / (1 - decay @ decay)
            scale = np.sqrt(
                np.outer(np.diag(np.linalg.inv(factors_covariance)), variances)
                / (effective - len(factors) - 1)
            )
            fitted = [
                {
                    factor: _interval(float(coefficients[i, j]), float(scale[i, j]))
                    for i, factor in enumerate(factors)
                }
                for j in range(len(positions) + 1)
            ]
            portfolio_beta = fitted[-1]
            beta = dict(zip(positions, fitted[:-1], strict=True))
    risk_scale = Decimal(1) if not reasons else fallback_scale
    if target_volatility is not None and vol.ci95[1] > 0:
        risk_scale = min(risk_scale, Decimal(str(target_volatility)) / Decimal(str(vol.ci95[1])))
    return RiskEstimate(
        "limited" if reasons else "ready",
        as_of,
        risk_scale,
        len(times),
        effective,
        reasons=reasons,
        covariance=covariance,
        volatility=vol,
        marginal_volatility=dict(zip(positions, map(float, marginal), strict=True)),
        component_volatility=dict(zip(positions, map(float, portfolio * marginal), strict=True)),
        beta=beta,
        portfolio_beta=portfolio_beta,
        provenance=provenance,
        **concentration,
    )
