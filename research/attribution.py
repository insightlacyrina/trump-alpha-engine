"""Evidence-aware CNY P&L attribution across Eastern calendar periods."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any, Literal
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
ZERO = Decimal(0)
Period = Literal["day", "week", "month"]
COMPONENTS = (
    "signal",
    "market",
    "entry_timing",
    "position_sizing",
    "execution_slippage",
    "commission",
    "margin_interest",
    "borrow_fee",
    "forward_funding",
    "dividend",
    "fx",
)


def _utc(value: datetime) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Attribution requires explicit timezone-aware timestamps")
    return value.astimezone(UTC)


def _amount(value: Any) -> Decimal | None:
    if value is None:
        return None
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("Attribution values must be finite")
    return amount


@dataclass(frozen=True, slots=True)
class AttributionSample:
    """A non-overlapping incremental P&L observation with additive signed components."""

    sample_id: str
    at: datetime
    available_at: datetime
    total_pnl_cny: Decimal | None
    components: Mapping[str, Decimal | None]
    source: str
    methods: Mapping[str, str] | None = None
    account_id: str | None = None

    def __post_init__(self) -> None:
        at = _utc(self.at)
        available_at = _utc(self.available_at)
        if available_at < at or not self.sample_id or not self.source:
            raise ValueError(
                "Attribution observation identity, source and chronological availability are required"
            )
        object.__setattr__(self, "at", at)
        object.__setattr__(self, "available_at", available_at)
        object.__setattr__(self, "total_pnl_cny", _amount(self.total_pnl_cny))
        object.__setattr__(
            self, "components", {key: _amount(value) for key, value in self.components.items()}
        )
        if self.methods is not None:
            object.__setattr__(self, "methods", dict(self.methods))


@dataclass(frozen=True, slots=True)
class ComponentAttribution:
    component: str
    known_pnl_cny: Decimal | None
    known_samples: int
    unknown_samples: int
    methods: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AttributionPeriod:
    period: Period
    start: datetime
    end: datetime
    as_of: datetime
    calendar_closed: bool
    account_id: str | None
    samples: int
    known_total_samples: int
    total_pnl_cny: Decimal | None
    known_total_pnl_cny: Decimal | None
    explained_on_known_total_cny: Decimal | None
    unattributed_on_known_total_cny: Decimal | None
    components: tuple[ComponentAttribution, ...]
    sources: tuple[str, ...]


def _period_bounds(day: date, period: Period, zone: ZoneInfo) -> tuple[datetime, datetime]:
    if period == "day":
        start, end = day, day + timedelta(days=1)
    elif period == "week":
        start = day - timedelta(days=day.weekday())
        end = start + timedelta(days=7)
    elif period == "month":
        start = day.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
    else:
        raise ValueError("Period must be day, week, or month")
    return datetime.combine(start, time.min, zone), datetime.combine(end, time.min, zone)


def attribute(
    rows: Iterable[AttributionSample],
    as_of: datetime,
    *,
    period: Period = "day",
    timezone: ZoneInfo = EASTERN,
    account_id: str | None = None,
    expected_components: Iterable[str] = COMPONENTS,
) -> list[AttributionPeriod]:
    """Aggregate only observations visible at the cutoff, preserving missing evidence."""
    as_of = _utc(as_of)
    _period_bounds(as_of.astimezone(timezone).date(), period, timezone)
    unique: dict[tuple[str | None, str], AttributionSample] = {}
    for row in rows:
        if row.available_at > as_of or (account_id is not None and row.account_id != account_id):
            continue
        key = row.account_id, row.sample_id
        prior = unique.get(key)
        if prior is None or prior.available_at < row.available_at:
            unique[key] = row
        elif prior.available_at == row.available_at and prior != row:
            raise ValueError("Conflicting attribution samples share an availability time")
    blocks: dict[tuple[datetime, datetime, str | None], list[AttributionSample]] = {}
    for row in unique.values():
        start, end = _period_bounds(row.at.astimezone(timezone).date(), period, timezone)
        blocks.setdefault((start, end, row.account_id), []).append(row)
    result = []
    expected = tuple(dict.fromkeys(expected_components))
    for (start, end, owner), group in sorted(blocks.items(), key=lambda item: (item[0][0], item[0][2] or "")):
        known_total = [row for row in group if row.total_pnl_cny is not None]
        total = sum((row.total_pnl_cny for row in known_total), ZERO) if known_total else None
        keys = {*expected, *(key for row in group for key in row.components)}
        components = []
        for key in sorted(keys):
            known = [row for row in group if row.components.get(key) is not None]
            amount = sum((row.components[key] for row in known), ZERO) if known else None
            methods = tuple(
                sorted({row.methods[key] for row in known if row.methods and row.methods.get(key)})
            )
            components.append(ComponentAttribution(key, amount, len(known), len(group) - len(known), methods))
        explained = (
            sum(
                (value for row in known_total for value in row.components.values() if value is not None),
                ZERO,
            )
            if known_total
            else None
        )
        residual = total - explained if total is not None else None
        result.append(
            AttributionPeriod(
                period,
                start,
                end,
                as_of,
                end.astimezone(UTC) <= as_of,
                owner,
                len(group),
                len(known_total),
                total if len(known_total) == len(group) else None,
                total,
                explained,
                residual,
                tuple(components),
                tuple(sorted({row.source for row in group})),
            )
        )
    return result


def _field(row: Any, key: str, default: Any = None) -> Any:
    return row.get(key, default) if isinstance(row, Mapping) else getattr(row, key, default)


def _delta(old: Any, new: Any, key: str) -> Decimal | None:
    former, current = _amount(_field(old, key)), _amount(_field(new, key))
    return current - former if former is not None and current is not None else None


def samples_from_marks(
    marks: Iterable[Any],
    opening_fx: Decimal,
    *,
    slippage_observed: bool = False,
    source: str = "portfolio_ledger",
) -> list[AttributionSample]:
    """Derive observable NAV changes from consecutive marks per account.

    Security selection, timing and sizing require independent counterfactual data.
    Prior to the first observed mark there is no measurable mark-to-mark interval.
    """
    fx = _amount(opening_fx)
    if fx is None or fx <= ZERO:
        raise ValueError("A positive opening USD/CNY FX rate is required")
    columns = {
        "commission": ("commissions_usd", -1),
        "margin_interest": ("margin_interest_usd", -1),
        "borrow_fee": ("borrow_fees_usd", -1),
        "forward_funding": ("forward_funding_usd", -1),
        "dividend": ("dividends_usd", 1),
    }
    if slippage_observed:
        columns["execution_slippage"] = "slippage_usd", -1
    grouped: dict[str | None, list[Any]] = {}
    for mark in marks:
        grouped.setdefault(_field(mark, "account_id"), []).append(mark)
    result = []
    for account, group in grouped.items():
        ordered = sorted(group, key=lambda mark: _utc(_field(mark, "at")))
        for old, new in pairwise(ordered):
            old_at = _utc(_field(old, "at"))
            new_at = _utc(_field(new, "at"))
            if old_at == new_at:
                raise ValueError("Concurrent mark revisions must be resolved before attribution")
            known_nav = not _field(old, "missing_symbols") and not _field(new, "missing_symbols")
            components: dict[str, Decimal | None] = dict.fromkeys(COMPONENTS)
            methods = {}

            total = _delta(old, new, "equity_cny") if known_nav else None
            components["fx"] = _delta(old, new, "fx_pnl_cny") if known_nav else None
            if components["fx"] is not None:
                methods["fx"] = "ledger_currency_decomposition"
            for category, (key, sign) in columns.items():
                value = _delta(old, new, key)
                if value is not None:
                    components[category] = sign * value * fx
                    methods[category] = "ledger_cost_delta_at_opening_fx"
            available = max(
                _utc(_field(new, "available_at", new_at)),
                _utc(_field(old, "available_at", old_at)),
            )
            result.append(
                AttributionSample(
                    f"{old_at.isoformat()}..{new_at.isoformat()}",
                    new_at,
                    available,
                    total,
                    components,
                    source,
                    methods,
                    account,
                )
            )
    return result
