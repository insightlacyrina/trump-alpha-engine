"""Public records for the local simulated portfolio and execution journal."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

ZERO = Decimal(0)
ONE = Decimal(1)
STARTING_CAPITAL_CNY = Decimal(10000)
QUANTITY_STEP = Decimal("0.000001")
PAPER_QUANTITY_STEP = Decimal("0.000000001")
OrderStatus = Literal["pending", "partially_filled", "filled", "canceled", "expired", "rejected"]
ACTIVE_STATUSES = frozenset({"pending", "partially_filled"})
TERMINAL_STATUSES = frozenset({"filled", "canceled", "expired", "rejected"})


@dataclass(frozen=True, slots=True)
class OrderRequest:
    order_id: str
    account_id: str
    symbol: str
    quantity: Decimal
    order_type: Literal["market", "limit", "stop", "stop_limit"]
    submitted_at: datetime
    price_hint: Decimal
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    extended_hours: bool = False
    time_in_force: Literal["day", "gtc", "ioc", "fok"] = "day"
    external_client_id: str | None = None
    reason: str | None = None
    instrument_type: str = "equity"
    sector: str | None = None
    multiplier: Decimal = ONE
    leverage: Decimal = Decimal(4)
    strategy_version: str | None = None
    event_id: str | None = None
    expires_at: datetime | None = None
    reduce_only: bool = False
    stop_loss_pct: Decimal | None = None
    hold_until: datetime | None = None

    @property
    def id(self) -> str:
        return self.order_id


@dataclass(frozen=True, slots=True)
class Order(OrderRequest):
    status: OrderStatus = "pending"
    filled_quantity: Decimal = ZERO
    filled_notional: Decimal = ZERO
    reserved_usd: Decimal = ZERO
    broker_order_id: str | None = None
    broker_status: str | None = None
    broker_intent: str | None = None
    status_reason: str | None = None
    updated_at: datetime | None = None
    triggered_at: datetime | None = None

    @property
    def remaining(self) -> Decimal:
        return self.quantity - self.filled_quantity

    @property
    def cancel_requested(self) -> bool:
        return self.broker_intent == "cancel_requested"


@dataclass(frozen=True, slots=True)
class Account:
    account_id: str
    kind: str
    opened_at: datetime
    initial_cny: Decimal
    initial_usd: Decimal
    initial_fx_cny_per_usd: Decimal
    initial_fx_source: str | None
    initial_fx_observed_at: datetime
    cash_usd: Decimal
    reserved_usd: Decimal
    realized_pnl_usd: Decimal
    slippage_usd: Decimal
    commissions_usd: Decimal
    margin_interest_usd: Decimal
    borrow_fees_usd: Decimal
    forward_funding_usd: Decimal
    dividends_usd: Decimal
    cash_cny: Decimal = ZERO
    net_converted_usd: Decimal = ZERO
    conversion_fees_usd: Decimal = ZERO
    conversion_fees_cny: Decimal = ZERO


@dataclass(frozen=True, slots=True)
class Lot:
    lot_id: str
    account_id: str
    symbol: str
    quantity: Decimal
    cost: Decimal
    opened_at: datetime
    instrument_type: str
    multiplier: Decimal
    sector: str | None


@dataclass(frozen=True, slots=True)
class Position:
    account_id: str
    symbol: str
    quantity: Decimal
    average_cost: Decimal
    realized_pnl: Decimal
    multiplier: Decimal
    instrument_type: str
    sector: str | None


@dataclass(frozen=True, slots=True)
class Fill:
    fill_id: str
    order_id: str
    account_id: str
    symbol: str
    quantity: Decimal
    price: Decimal
    at: datetime
    commission: Decimal
    slippage_usd: Decimal
    realized_pnl_usd: Decimal
    closed_quantity: Decimal = ZERO
    multiplier: Decimal = ONE
    received_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class NetWorth:
    account_id: str
    mark_id: str
    at: datetime
    fx_cny_per_usd: Decimal
    fx_source: str | None
    fx_source_url: str | None
    fx_observed_at: datetime
    cash_usd: Decimal
    reserved_usd: Decimal
    cash_available_usd: Decimal
    restricted_short_proceeds_usd: Decimal
    margin_loan_usd: Decimal
    equity_usd: Decimal
    equity_cny: Decimal
    total_pnl_cny: Decimal
    securities_pnl_cny: Decimal
    fx_pnl_cny: Decimal
    realized_pnl_usd: Decimal
    unrealized_pnl_usd: Decimal
    gross_exposure_usd: Decimal
    net_exposure_usd: Decimal
    margin_used_usd: Decimal
    maintenance_required_usd: Decimal
    margin_excess_usd: Decimal
    buying_power_usd: Decimal
    high_water_equity_cny: Decimal
    drawdown: Decimal
    slippage_usd: Decimal
    commissions_usd: Decimal
    margin_interest_usd: Decimal
    borrow_fees_usd: Decimal
    forward_funding_usd: Decimal
    dividends_usd: Decimal
    missing_symbols: tuple[str, ...]
    cash_cny: Decimal = ZERO
    net_converted_usd: Decimal = ZERO
    conversion_fees_usd: Decimal = ZERO
    conversion_fees_cny: Decimal = ZERO


@dataclass(frozen=True, slots=True)
class CurrencyConversion:
    account_id: str
    conversion_id: str
    from_currency: Literal["USD", "CNY"]
    to_currency: Literal["USD", "CNY"]
    amount: Decimal
    converted_amount: Decimal
    rate: Decimal
    fee: Decimal
    at: datetime
    source_url: str | None
    fx_observed_at: datetime


@dataclass(frozen=True, slots=True)
class Financing:
    account_id: str
    day: date
    at: datetime
    margin_loan_usd: Decimal
    margin_interest_usd: Decimal
    borrow_fees_usd: Decimal
    forward_funding_usd: Decimal
    missing_borrow_rates: tuple[str, ...]
    method: Literal["daily", "intraday"] = "daily"


@dataclass(frozen=True, slots=True)
class JournalEntry:
    entry_id: str
    account_id: str
    at: datetime
    category: str
    symbol: str | None
    cash_delta_usd: Decimal
    details: dict
    cash_delta_cny: Decimal = ZERO
