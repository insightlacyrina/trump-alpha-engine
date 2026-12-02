"""Deterministic simulation account circuit breaker and recovery policy."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

from portfolio.types import ONE, ZERO

StateName = Literal["NORMAL", "DE_RISK", "HALTED", "REVIEW", "RECOVERY", "INSOLVENT"]


@dataclass(frozen=True, slots=True)
class RiskState:
    state: StateName = "NORMAL"
    reason: str = "initial"
    since: datetime | None = None
    recovery_equity_cny: Decimal | None = None
    reviewer: str | None = None
    operator_note: str | None = None

    @property
    def blocks_entries(self) -> bool:
        return self.state in {"DE_RISK", "HALTED", "REVIEW", "INSOLVENT"}


@dataclass(frozen=True, slots=True)
class RecoveryRules:
    warn_drawdown: Decimal
    halt_drawdown: Decimal
    recovery_gross: Decimal
    recovery_loss: Decimal


def evaluate(
    current: RiskState,
    at: datetime,
    *,
    equity_cny: Decimal | None,
    high_water_cny: Decimal,
    has_exposure: bool,
    rules: RecoveryRules | None,
) -> RiskState:
    if current.state == "INSOLVENT":
        return current
    if equity_cny is not None and equity_cny <= ZERO:
        return RiskState("INSOLVENT", "nonpositive_equity", at)
    if current.state == "HALTED":
        if current.reason == "operator_permanent_halt":
            return current
        if not has_exposure and equity_cny is not None:
            return RiskState("REVIEW", "exposure_cleared_after_halt", at)
        return current
    if current.state == "REVIEW" or equity_cny is None or rules is None or high_water_cny <= ZERO:
        return current
    drawdown = ONE - equity_cny / high_water_cny
    if current.state == "RECOVERY":
        anchor = current.recovery_equity_cny
        if not anchor or equity_cny <= anchor * (ONE - rules.recovery_loss):
            return RiskState("HALTED", "recovery_loss_limit", at)
        if drawdown <= rules.warn_drawdown / 2:
            return RiskState("NORMAL", "recovery_high_water_recovered", at)
        return current
    if drawdown >= rules.halt_drawdown:
        return RiskState("HALTED", "maximum_drawdown", at)
    if drawdown >= rules.warn_drawdown:
        if current.state == "DE_RISK" and not has_exposure:
            return RiskState("REVIEW", "drawdown_warning_flat_account", at)
        return current if current.state == "DE_RISK" else RiskState("DE_RISK", "drawdown_warning", at)
    if current.state == "DE_RISK" and drawdown <= rules.warn_drawdown * Decimal(".8"):
        return RiskState("NORMAL", "drawdown_warning_cleared", at)
    return current
