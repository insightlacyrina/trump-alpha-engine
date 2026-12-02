from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from portfolio.decision import ONE, ZERO, decimal, fraction
from research.adaptive import TRADE_TARGET, CalibrationModel
from research.surprise import proposal_net


@dataclass(frozen=True, slots=True)
class Allocation:
    leverage: Decimal
    reason: str


def allocate(
    *,
    cap: Decimal,
    expected_net: Decimal | None,
    independent_samples: int,
    calibrated_confidence: Decimal | None,
    return_volatility: Decimal | None,
    spread: Decimal,
    drawdown: Decimal,
    vix: Decimal | None,
    policy_uncertainty: Decimal,
    horizon: str,
    risk_correlation: Decimal,
) -> Allocation:
    """Bounded risk budget. Uncalibrated scores never enter Kelly sizing."""
    cap = min(Decimal(4) if horizon == "1h" else Decimal(2), max(ZERO, cap))
    if expected_net is not None and expected_net <= ZERO and independent_samples >= 20:
        return Allocation(ZERO, "nonpositive_empirical_net_expectancy")
    if spread >= Decimal(".012") or drawdown >= Decimal(".25"):
        return Allocation(ZERO, "market_or_portfolio_risk")
    if (
        expected_net is None
        or independent_samples < 30
        or calibrated_confidence is None
        or return_volatility is None
        or return_volatility <= ZERO
    ):
        return Allocation(min(cap, ONE), "insufficient_independent_evidence_for_leverage")
    confidence = fraction(calibrated_confidence)
    if confidence < Decimal(".55"):
        return Allocation(ZERO, "low_calibrated_reliability")
    capped_risk = max(Decimal(".01"), return_volatility)
    opportunity = min(cap, ONE + expected_net / capped_risk)
    scale = (ONE - fraction(risk_correlation) / 2) * (ONE - fraction(policy_uncertainty) / 2)
    scale *= max(ZERO, ONE - drawdown * 2)
    if vix is not None and vix > 25:
        scale *= Decimal(25) / vix
    return Allocation(min(cap, max(ZERO, opportunity * scale)), "cost_and_volatility_risk_budget")


def proposal_expectancy(
    payload: dict, symbol: str, horizon: str, short: bool, spread: Decimal, *, observed_at: datetime | None = None,
):
    net, independent, volatility = proposal_net(
        payload, symbol, horizon, "short" if short else "long", float(spread), observed_at=observed_at
    )
    return (
        decimal(net) if net is not None else None,
        independent,
        decimal(volatility) if volatility is not None else None,
    )


def approved_probability(
    root: Path, digest: str | None, model_version: str | None, score: Decimal, observed_at: datetime,
) -> Decimal | None:
    if digest is None or not model_version:
        return None
    artifact = root / "research" / "calibration" / (digest + ".json")
    try:
        with artifact.open("rb") as file:
            raw = file.read(256_001)
        if len(raw) > 256_000 or hashlib.sha256(raw).hexdigest() != digest:
            return None
        report = json.loads(raw)
        draft = report["calibration"]
        stats = report["calibration_metrics"]
        if (draft["reason"] != "eligible_for_review" or stats["mode"] != "forward"
                or stats["target"] != TRADE_TARGET):
            return None
        parameters = draft["model"]
        for key in ("fitted_at", "training_cutoff"):
            parameters[key] = datetime.fromisoformat(parameters[key])
        model = CalibrationModel(**parameters)
        if (model.model_version != model_version or model.target != TRADE_TARGET
                or model.training_cutoff >= model.fitted_at or model.training_samples < 100
                or model.validation_samples < 20 or not (.1 <= model.slope <= 3)
                or not math.isfinite(model.intercept) or abs(model.intercept) > 3
                or not 0 <= model.validation_brier < model.baseline_brier <= 1
                or not 0 <= model.validation_log_loss < model.baseline_log_loss):
            return None
        return decimal(model.predict(float(score), at=observed_at))
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return None
