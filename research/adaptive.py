"""Mature-outcome calibration and review-only risk estimates."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import mean, variance
from typing import Literal

TARGET = "policy_implemented_30d"
TRADE_TARGET = "trade_positive_net"
_FORWARD = "forward"
_EPS = 1e-6
Mode = Literal["forward", "offline_fixture", "offline_historical"]
_MODES = {"forward", "offline_fixture", "offline_historical"}


@dataclass(frozen=True, slots=True)
class PredictionTarget:
    name: str
    horizon: timedelta
    definition: str


TARGETS = {
    TARGET: PredictionTarget(
        TARGET,
        timedelta(days=30),
        "Official enactment or documented implementation of the specific predicted measure "
        "by 30 calendar days after prediction. A negative label requires authoritative coverage "
        "through maturity confirming that the measure had not been implemented.",
    ),
    TRADE_TARGET: PredictionTarget(
        TRADE_TARGET,
        timedelta(days=1),
        "Positive signed net paper P&L, after modeled execution and financing costs, at the "
        "prespecified 24-hour mark. An unavailable executable mark leaves the label unknown.",
    ),
}


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Research observations require explicit timezone-aware timestamps")
    return value.astimezone(UTC)


def _probability(value: float) -> float:
    value = float(value)
    if not 0 <= value <= 1 or not math.isfinite(value):
        raise ValueError("Prediction probabilities must be finite and within [0,1]")
    return value


def _maturity(target: str) -> timedelta:
    try:
        return TARGETS[target].horizon
    except KeyError as exc:
        raise ValueError(f"Unknown prediction target: {target}") from exc


@dataclass(frozen=True, slots=True)
class OutcomeEvidence:
    kind: Literal["official_enactment", "official_coverage", "execution_ledger", "fixture"]
    source_id: str
    source_url: str | None = None
    event_at: datetime | None = None
    verified_through: datetime | None = None


@dataclass(frozen=True, slots=True)
class Outcome:
    prediction_id: str
    score: float
    target: str
    predicted_at: datetime
    due_at: datetime
    outcome: bool | None = None
    observed_at: datetime | None = None
    regime: str | None = None
    provenance: OutcomeEvidence | None = None
    mode: Mode = "forward"
    model_version: str = "unknown"
    available_at: datetime | None = None

    def __post_init__(self) -> None:
        predicted, due = _utc(self.predicted_at), _utc(self.due_at)
        available = _utc(self.available_at) if self.available_at is not None else predicted
        observed = _utc(self.observed_at) if self.observed_at is not None else None
        if due != predicted + _maturity(self.target):
            raise ValueError("Outcome maturity must follow the fixed prediction-target horizon")
        if available < predicted:
            raise ValueError("A prediction cannot become available before it was made")
        if self.outcome is not None and (not isinstance(self.outcome, bool) or observed is None):
            raise ValueError("A binary label requires an observation time")
        if observed is not None and observed < max(due, available):
            raise ValueError("Outcome observation precedes fixed maturity or prediction availability")
        if not self.prediction_id or not self.model_version or self.mode not in _MODES:
            raise ValueError("Prediction identity, model version, and known sample mode are required")
        object.__setattr__(self, "score", _probability(self.score))
        object.__setattr__(self, "predicted_at", predicted)
        object.__setattr__(self, "due_at", due)
        object.__setattr__(self, "available_at", available)
        object.__setattr__(self, "observed_at", observed)


@dataclass(frozen=True, slots=True)
class CalibrationBin:
    lower: float
    upper: float
    count: int
    mean_probability: float | None
    observed_rate: float | None
    observed_rate_ci95: tuple[float, float] | None


@dataclass(frozen=True, slots=True)
class CalibrationReport:
    target: str
    mode: Mode
    as_of: datetime
    model_version: str | None
    predictions: int
    due: int
    mature: int
    positives: int
    unknown: int
    pending: int
    brier_score: float | None
    log_loss: float | None
    expected_calibration_error: float | None
    bins: tuple[CalibrationBin, ...]


@dataclass(frozen=True, slots=True)
class CalibrationModel:
    target: str
    model_version: str
    fitted_at: datetime
    training_cutoff: datetime
    training_samples: int
    validation_samples: int
    slope: float
    intercept: float
    baseline_brier: float
    validation_brier: float
    baseline_log_loss: float
    validation_log_loss: float

    def predict(self, probability: float, *, at: datetime | None = None) -> float:
        if at is not None and _utc(at) < self.fitted_at:
            raise ValueError("Calibration cannot be applied before it was fitted")
        return _scaled(_probability(probability), self.slope, self.intercept)


@dataclass(frozen=True, slots=True)
class CalibrationDecision:
    model: CalibrationModel | None
    reason: str


@dataclass(frozen=True, slots=True)
class DriftReport:
    target: str
    mode: Mode
    model_version: str | None
    as_of: datetime
    reference_samples: int
    recent_samples: int
    reference_brier: float | None
    recent_brier: float | None
    brier_change: float | None
    brier_standard_error: float | None
    observed_rate_change: float | None
    mean_prediction_error_change: float | None
    population_stability_index: float | None
    population_shift: bool | None
    status: Literal["insufficient", "stable", "drifting"]


@dataclass(frozen=True, slots=True)
class LeverageProposal:
    intraday: float
    overnight: float
    action: Literal["hold", "reduce"]
    rationale: tuple[str, ...]
    requires_review: bool = True


def _evidence_mature(row: Outcome) -> bool:
    evidence = row.provenance
    if row.outcome is None or row.observed_at is None or evidence is None or not evidence.source_id:
        return False
    if row.mode == "offline_fixture":
        return evidence.kind == "fixture"
    if row.target == TARGET:
        if not evidence.source_url:
            return False
        if row.outcome:
            return (
                evidence.kind == "official_enactment"
                and evidence.event_at is not None
                and row.predicted_at < _utc(evidence.event_at) <= row.due_at
            )
        return (
            evidence.kind == "official_coverage"
            and evidence.verified_through is not None
            and row.due_at <= _utc(evidence.verified_through) <= row.observed_at
        )
    return evidence.kind == "execution_ledger" and (
        evidence.verified_through is not None
        and row.due_at <= _utc(evidence.verified_through) <= row.observed_at
    )


def _rows(
    rows: Iterable[Outcome],
    at: datetime,
    target: str,
    mode: Mode,
    model_version: str | None,
) -> tuple[dict[str, Outcome], list[Outcome]]:
    _maturity(target)
    if mode not in _MODES:
        raise ValueError("Unknown sample mode")
    predictions: dict[str, Outcome] = {}
    labels: dict[str, Outcome] = {}
    for row in rows:
        if (
            row.target != target
            or row.mode != mode
            or row.available_at > at
            or (model_version is not None and row.model_version != model_version)
        ):
            continue
        prior = predictions.setdefault(row.prediction_id, row)
        if (prior.score, prior.predicted_at, prior.due_at, prior.model_version) != (
            row.score,
            row.predicted_at,
            row.due_at,
            row.model_version,
        ):
            raise ValueError("Prediction identity has conflicting original probabilities or provenance")
        if row.observed_at is None or row.observed_at > at or row.due_at > at:
            continue
        last_label = labels.get(row.prediction_id)
        if last_label is None or last_label.observed_at < row.observed_at:
            labels[row.prediction_id] = row
        elif last_label.observed_at == row.observed_at and (
            last_label.outcome != row.outcome or last_label.provenance != row.provenance
        ):
            raise ValueError("Conflicting label revisions share an availability time")
    mature = sorted(
        (row for row in labels.values() if _evidence_mature(row)),
        key=lambda row: (row.predicted_at, row.prediction_id),
    )
    return predictions, mature


def _mean(values: Iterable[float]) -> float | None:
    values = list(values)
    return mean(values) if values else None


def _bounded(p: float) -> float:
    return max(_EPS, min(1 - _EPS, p))


def _log_loss(p: float, label: bool) -> float:
    p = _bounded(p)
    return -math.log(p) if label else -math.log1p(-p)


def _logit(p: float) -> float:
    p = _bounded(p)
    return math.log(p) - math.log1p(-p)


def _sigmoid(x: float) -> float:
    x = max(-50.0, min(50.0, x))
    return 1 / (1 + math.exp(-x))


def _scaled(p: float, a: float, b: float) -> float:
    return _sigmoid(a * _logit(p) + b)


def _wilson(successes: int, n: int) -> tuple[float, float]:
    p = successes / n
    z = 1.959963984540054
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    width = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return max(0.0, center - width), min(1.0, center + width)


def _version(rows: Iterable[Outcome]) -> str | None:
    versions = {row.model_version for row in rows}
    return next(iter(versions)) if len(versions) == 1 else None


def score_predictions(
    rows: Iterable[Outcome],
    as_of: datetime,
    *,
    bins: int = 10,
    target: str = TARGET,
    mode: Mode = "forward",
    model_version: str | None = None,
) -> CalibrationReport:
    if not 1 <= bins <= 100:
        raise ValueError("Calibration requires 1 to 100 probability bins")
    as_of = _utc(as_of)
    predictions, mature = _rows(rows, as_of, target, mode, model_version)
    grouped: list[list[Outcome]] = [[] for _ in range(bins)]
    for row in mature:
        grouped[min(bins - 1, int(row.score * bins))].append(row)
    histogram = []
    ece = 0.0
    for index, group in enumerate(grouped):
        count = len(group)
        successes = sum(row.outcome for row in group)
        predicted = _mean(row.score for row in group)
        actual = successes / count if count else None
        if count:
            ece += count / len(mature) * abs(predicted - actual)
        histogram.append(
            CalibrationBin(
                index / bins,
                (index + 1) / bins,
                count,
                predicted,
                actual,
                _wilson(successes, count) if count else None,
            )
        )
    due = sum(row.due_at <= as_of for row in predictions.values())
    return CalibrationReport(
        target,
        mode,
        as_of,
        _version(predictions.values()),
        len(predictions),
        due,
        len(mature),
        sum(row.outcome for row in mature),
        due - len(mature),
        len(predictions) - due,
        _mean((row.score - row.outcome) ** 2 for row in mature),
        _mean(_log_loss(row.score, row.outcome) for row in mature),
        ece if mature else None,
        tuple(histogram),
    )


def _objective(sample: list[tuple[float, bool]], a: float, b: float, regularization: float) -> float:
    return mean(_log_loss(_sigmoid(a * value + b), label) for value, label in sample) + (
        regularization * ((a - 1) ** 2 + b * b) / 2
    )


def _fit(
    train: list[Outcome],
    incumbent: tuple[float, float],
    regularization: float,
    max_change: float,
) -> tuple[float, float]:
    sample = [(_logit(row.score), row.outcome) for row in train]
    a, b = incumbent
    n = len(sample)
    a_range = max(0.05, a - max_change), min(3.0, a + max_change)
    b_range = max(-2.0, b - max_change), min(2.0, b + max_change)
    for _ in range(50):
        g_a = regularization * (a - 1)
        g_b = regularization * b
        h_aa = h_bb = regularization
        h_ab = 0.0
        for x, y in sample:
            t = _sigmoid(a * x + b)
            error = (t - y) / n
            weight = t * (1 - t) / n
            g_a += error * x
            g_b += error
            h_aa += weight * x * x
            h_ab += weight * x
            h_bb += weight
        determinant = h_aa * h_bb - h_ab * h_ab
        step_a = (h_bb * g_a - h_ab * g_b) / determinant
        step_b = (h_aa * g_b - h_ab * g_a) / determinant
        if max(abs(step_a), abs(step_b)) < 1e-8:
            break
        best = _objective(sample, a, b, regularization)
        for power in range(12):
            size = 2 ** (-power)
            next_a = max(a_range[0], min(a_range[1], a - size * step_a))
            next_b = max(b_range[0], min(b_range[1], b - size * step_b))
            if _objective(sample, next_a, next_b, regularization) < best - 1e-12:
                a, b = next_a, next_b
                break
        else:
            break
    return a, b


def _losses(rows: list[Outcome], model: tuple[float, float] | None) -> tuple[float, float]:
    estimates = [(row.score if model is None else _scaled(row.score, *model), row.outcome) for row in rows]
    return mean((p - y) ** 2 for p, y in estimates), mean(_log_loss(p, y) for p, y in estimates)


def _enough(rows: list[Outcome], minimum: int, per_class: int) -> bool:
    positives = sum(row.outcome for row in rows)
    return len(rows) >= minimum and min(positives, len(rows) - positives) >= per_class


def evaluate_calibration(
    rows: Iterable[Outcome],
    as_of: datetime,
    *,
    target: str = TARGET,
    model_version: str | None = None,
    previous: CalibrationModel | None = None,
    min_samples: int = 100,
    min_per_class: int = 20,
    cadence: timedelta = timedelta(days=7),
    regularization: float = 0.05,
    max_update: float = 0.25,
) -> CalibrationDecision:
    """Fit forward data only, comparing models on a chronological, maturity-purged holdout."""
    as_of = _utc(as_of)
    if (
        min_samples < 100
        or min_per_class < 20
        or cadence < timedelta(days=7)
        or not math.isfinite(regularization)
        or regularization <= 0
        or not 0 < max_update <= 0.25
    ):
        raise ValueError("Calibration requires the minimum sample, cadence, and stability controls")
    if previous is not None and previous.target != target:
        raise ValueError("Incumbent calibrated a different target")
    if previous is not None and model_version not in {None, previous.model_version}:
        raise ValueError("Incumbent calibrated a different model version")
    source = tuple(rows)
    chosen_version = model_version or (previous.model_version if previous else None)
    _, sample = _rows(source, as_of, target, _FORWARD, chosen_version)
    version = _version(sample)
    if version is None or version == "unknown":
        return CalibrationDecision(None, "insufficient_single_version_forward_evidence")
    if previous is not None and as_of < previous.fitted_at + cadence:
        return CalibrationDecision(None, "cadence_not_elapsed")
    if not _enough(sample, min_samples, min_per_class):
        return CalibrationDecision(None, "insufficient_mature_samples")
    split = sample[(len(sample) * 4) // 5].predicted_at
    if previous is not None:
        split = max(split, previous.fitted_at)
    _, train = _rows(source, split - timedelta(microseconds=1), target, _FORWARD, version)
    validate = [row for row in sample if row.predicted_at >= split]
    if not _enough(train, min_samples, min_per_class) or not _enough(validate, 20, 5):
        return CalibrationDecision(None, "insufficient_temporally_separated_samples")
    baseline = (previous.slope, previous.intercept) if previous else None
    candidate = _fit(train, baseline or (1.0, 0.0), regularization, max_update)
    old_brier, old_log = _losses(validate, baseline)
    new_brier, new_log = _losses(validate, candidate)
    if not (new_brier < old_brier - 1e-6 and new_log < old_log - 1e-6):
        return CalibrationDecision(None, "holdout_scores_did_not_improve")
    middle = len(validate) // 2
    for block in (validate[:middle], validate[middle:]):
        old_block = _losses(block, baseline)
        new_block = _losses(block, candidate)
        if any(after > before + 1e-6 for before, after in zip(old_block, new_block, strict=True)):
            return CalibrationDecision(None, "holdout_improvement_unstable")
    return CalibrationDecision(
        CalibrationModel(
            target,
            version,
            as_of,
            split,
            len(train),
            len(validate),
            *candidate,
            old_brier,
            new_brier,
            old_log,
            new_log,
        ),
        "eligible_for_review",
    )


def calibrate(rows: Iterable[Outcome], as_of: datetime, **options) -> CalibrationModel | None:
    return evaluate_calibration(rows, as_of, **options).model


def _psi(reference: list[Outcome], recent: list[Outcome]) -> float:
    def distribution(rows: list[Outcome]) -> list[float]:
        counts = [0.5] * 10
        for row in rows:
            counts[min(9, int(row.score * 10))] += 1
        return [value / (len(rows) + 5) for value in counts]

    return sum(
        (new - old) * math.log(new / old)
        for old, new in zip(distribution(reference), distribution(recent), strict=True)
    )


def detect_drift(
    rows: Iterable[Outcome],
    as_of: datetime,
    *,
    target: str = TARGET,
    mode: Mode = "forward",
    model_version: str | None = None,
    recent_days: int = 30,
    reference_days: int = 90,
    minimum_per_window: int = 30,
    material_brier_change: float = 0.03,
) -> DriftReport:
    as_of = _utc(as_of)
    if min(recent_days, reference_days) < 1 or minimum_per_window < 2 or material_brier_change <= 0:
        raise ValueError("Positive drift windows, change threshold and at least two outcomes are required")
    _, mature = _rows(rows, as_of, target, mode, model_version)
    version = _version(mature)
    latest = as_of - _maturity(target)
    recent_start = latest - timedelta(days=recent_days)
    reference_start = recent_start - timedelta(days=reference_days)
    reference = [row for row in mature if reference_start < row.predicted_at <= recent_start]
    recent = [row for row in mature if recent_start < row.predicted_at <= latest]
    counts = len(reference), len(recent)
    if version is None or min(counts) < minimum_per_window:
        return DriftReport(
            target,
            mode,
            version,
            as_of,
            *counts,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "insufficient",
        )
    ref_brier = [(row.score - row.outcome) ** 2 for row in reference]
    recent_brier = [(row.score - row.outcome) ** 2 for row in recent]
    ref_mean, recent_mean = mean(ref_brier), mean(recent_brier)
    error = math.sqrt(variance(ref_brier) / len(reference) + variance(recent_brier) / len(recent))
    change = recent_mean - ref_mean
    rate_change = mean(row.outcome for row in recent) - mean(row.outcome for row in reference)
    residual_change = mean(row.outcome - row.score for row in recent) - mean(
        row.outcome - row.score for row in reference
    )
    psi = _psi(reference, recent)
    return DriftReport(
        target,
        mode,
        version,
        as_of,
        *counts,
        ref_mean,
        recent_mean,
        change,
        error,
        rate_change,
        residual_change,
        psi,
        psi >= 0.25,
        "drifting" if change >= max(material_brier_change, 1.96 * error) else "stable",
    )


def propose_leverage(
    report: CalibrationReport,
    drift: DriftReport,
    *,
    current_intraday: float = 4,
    current_overnight: float = 2,
    minimum_samples: int = 100,
) -> LeverageProposal:
    if any(not math.isfinite(value) or value < 1 for value in (current_intraday, current_overnight)):
        raise ValueError("Current shadow leverage must be finite and at least one")
    intraday, overnight = min(4, current_intraday), min(2, current_overnight)
    if intraday < current_intraday or overnight < current_overnight:
        return LeverageProposal(intraday, overnight, "reduce", ("configured_leverage_exceeds_proposal_caps",))
    aligned = (report.target, report.model_version, report.as_of) == (
        drift.target,
        drift.model_version,
        drift.as_of,
    )
    if report.mode != _FORWARD or drift.mode != _FORWARD or not aligned:
        return LeverageProposal(intraday, overnight, "hold", ("no_matching_forward_validation",))
    if (
        report.mature < max(100, minimum_samples)
        or drift.status == "insufficient"
        or report.model_version is None
    ):
        return LeverageProposal(intraday, overnight, "hold", ("insufficient_mature_outcomes",))
    if drift.status == "drifting" or drift.population_shift:
        return LeverageProposal(
            max(1, intraday * 0.75),
            max(1, overnight * 0.75),
            "reduce",
            (
                "recent_forecast_error_deteriorated"
                if drift.status == "drifting"
                else "score_population_shifted",
            ),
        )
    return LeverageProposal(
        intraday, overnight, "hold", ("forward_calibration_does_not_measure_margin_risk",)
    )
