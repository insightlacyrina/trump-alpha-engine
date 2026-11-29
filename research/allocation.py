"""Bounded inference admission based on research value and coverage."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass


@dataclass(frozen=True, slots=True)
class InferenceValue:
    event_importance: float
    information_novelty: float
    trading_opportunity: float
    expected_alpha: float | None
    value_of_information: float

    def record(self) -> dict:
        return asdict(self)


def _score(value) -> float:
    if value is None:
        return 0.0
    number = float(value)
    return min(1.0, max(0.0, number)) if math.isfinite(number) else 0.0


def inference_value(screen: dict, exposures: list[dict], *, public: bool) -> InferenceValue:
    importance = _score(screen.get("relevance"))
    novelty = _score(screen.get("novelty"))
    evidence = 1.0 if public else 0.0
    mechanism = max((_score(row.get("weight")) for row in exposures if row.get("ticker")), default=0.0)
    opportunity = mechanism * (.6 + .4 * float(bool(screen.get("substantive_policy"))))
    # Admissions have no causal return estimate. The opportunity score is exposure-based coverage.
    voi = evidence * (.20 * importance + .35 * novelty + .45 * opportunity)
    return InferenceValue(importance, novelty, opportunity, None, voi)
