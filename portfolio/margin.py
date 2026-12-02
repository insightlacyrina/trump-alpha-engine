"""Shared initial/maintenance, concentration, gross and cost projection."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal

from portfolio.types import ONE, ZERO


@dataclass(frozen=True, slots=True)
class Exposure:
    symbol: str
    sector: str | None
    notional: Decimal
    estimated_cost: Decimal = ZERO


@dataclass(frozen=True, slots=True)
class BuyingPower:
    capacity: Decimal
    binding: str
    nominal_leverage: Decimal
    effective_leverage: Decimal
    projected_exposure: Decimal
    projected_cost: Decimal
    initial_required: Decimal
    maintenance_required: Decimal
    constraints: dict[str, Decimal]


def requirements(
    exposures: Iterable[Exposure], leverage: Decimal, rates: Callable[[str, Decimal], tuple[Decimal, Decimal]],
) -> tuple[Decimal, Decimal]:
    initial = maintenance = ZERO
    for item in exposures:
        first, ongoing = rates(item.symbol, leverage)
        initial += item.notional * first
        maintenance += item.notional * ongoing
    return initial, maintenance


def capacity(
    exposures: tuple[Exposure, ...],
    *,
    equity: Decimal,
    leverage: Decimal,
    rates: Callable[[str, Decimal], tuple[Decimal, Decimal]],
    cost_rate: Decimal = ZERO,
    symbol: str = "",
    sector: str | None = None,
    max_symbol: Decimal | None = None,
    max_sector: Decimal | None = None,
    gross_limit: Decimal | None = None,
    marginable: bool = True,
) -> BuyingPower:
    projected_cost = sum((item.estimated_cost for item in exposures), ZERO)
    gross = sum((item.notional for item in exposures), ZERO)
    equity_after_reservations = equity - projected_cost
    first, ongoing = rates(symbol, leverage)
    if not marginable:
        first = ONE
    gross_cap = min(leverage, gross_limit) if gross_limit is not None else leverage
    initial, maintenance = requirements(exposures, leverage, rates)
    if gross_cap <= ZERO:
        return BuyingPower(ZERO, "risk_state", leverage, ZERO, gross, projected_cost, initial, maintenance, {})
    exposure_rate = ONE / gross_cap
    limits = {
        "maximum_gross_leverage": (equity_after_reservations - gross * exposure_rate) / (exposure_rate + cost_rate),
        "symbol_initial_margin": (equity_after_reservations - initial) / (first + cost_rate),
        "maintenance_margin_buffer": (equity_after_reservations - maintenance) / (ongoing + cost_rate),
    }
    if symbol and max_symbol is not None:
        symbol_notional = sum((item.notional for item in exposures if item.symbol == symbol), ZERO)
        limits["single_symbol_limit"] = (
            equity_after_reservations - symbol_notional / max_symbol
        ) / (ONE / max_symbol + cost_rate)
    if symbol and max_sector is not None:
        sector_notional = sum((item.notional for item in exposures if item.sector == sector), ZERO)
        limits["sector_limit"] = (
            equity_after_reservations - sector_notional / max_sector
        ) / (ONE / max_sector + cost_rate)
    cause = min(limits, key=limits.get)
    rate = max(exposure_rate, first, ongoing, ONE / max_symbol if max_symbol else ZERO,
               ONE / max_sector if max_sector else ZERO)
    return BuyingPower(
        max(ZERO, limits[cause]), cause, leverage, ONE / (rate + cost_rate), gross,
        projected_cost, initial, maintenance, limits,
    )
