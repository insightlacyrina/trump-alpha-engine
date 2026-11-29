from __future__ import annotations

import asyncio
import hashlib
import re
import time as wall_time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

from quant.calendar import EASTERN, SessionClock, utc

from .broker import BrokerAdapter, BrokerRejected, BrokerUnavailable, BrokerUpdate
from .ledger import InsufficientBuyingPower
from .types import ACTIVE_STATUSES, ONE, ZERO, Account, Order, OrderRequest, Position

SUPPORTED_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,11}")
TERMINAL_BROKER = {
    "canceled": "canceled",
    "cancelled": "canceled",
    "expired": "expired",
    "rejected": "rejected",
}
QUANTITY_TICK = Decimal("0.000001")


class ExecutionRejected(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class RiskLimits:
    intraday_leverage: Decimal = Decimal(4)
    overnight_leverage: Decimal = Decimal(2)
    max_symbol: Decimal = Decimal("0.50")
    max_sector: Decimal = Decimal("0.80")
    maintenance_rate: Decimal = Decimal("0.25")
    max_drawdown: Decimal | None = None
    max_quantity: Decimal = Decimal(1000000)
    quote_age: timedelta = timedelta(seconds=3)
    simulated_latency: timedelta = timedelta(milliseconds=300)
    close_assessment_minutes: int = 30
    close_restrict_minutes: int = 15
    close_reduce_minutes: int = 5
    symbol_initial_margin: dict[str, Decimal] = field(default_factory=dict)
    symbol_maintenance_margin: dict[str, Decimal] = field(default_factory=dict)
    maintenance_buffer: Decimal = ZERO
    max_positions: int | None = None
    min_cash_fraction: Decimal = ZERO
    max_spread_fraction: Decimal | None = None
    trailing_stop_fraction: Decimal | None = None
    benchmark_circuit_fraction: Decimal | None = None
    benchmark_window_seconds: int = 60
    benchmark_symbol: str = "SPY"

    def __post_init__(self) -> None:
        if not (self.intraday_leverage >= ONE and self.overnight_leverage >= ONE):
            raise ValueError("Invalid gross leverage limits")
        intraday = min(self.intraday_leverage, Decimal(4))
        object.__setattr__(self, "intraday_leverage", intraday)
        object.__setattr__(self, "overnight_leverage", min(self.overnight_leverage, intraday, Decimal(2)))
        if not (
            ZERO < self.max_symbol <= 10
            and ZERO < self.max_sector <= 10
            and ZERO < self.maintenance_rate <= ONE
        ):
            raise ValueError("Invalid concentration or maintenance limits")
        if self.max_drawdown is not None and not ZERO < self.max_drawdown <= ONE:
            raise ValueError("Invalid drawdown limit")
        if (
            not 1
            <= self.close_reduce_minutes
            < self.close_restrict_minutes
            < self.close_assessment_minutes
            <= 120
        ):
            raise ValueError("Close windows must be distinct and ordered")
        for attribute in ("symbol_initial_margin", "symbol_maintenance_margin"):
            rates = getattr(self, attribute)
            if any(
                not SUPPORTED_SYMBOL.fullmatch(symbol) or not ZERO < fraction <= ONE
                for symbol, fraction in rates.items()
            ):
                raise ValueError("Invalid per-symbol margin fraction")
            object.__setattr__(self, attribute, dict(rates))
        if (
            not ZERO <= self.maintenance_buffer <= ONE
            or not ZERO <= self.min_cash_fraction <= ONE
            or self.max_positions is not None
            and self.max_positions < 1
            or self.max_spread_fraction is not None
            and not ZERO < self.max_spread_fraction < ONE
        ):
            raise ValueError("Invalid optional portfolio risk guard")
        extra = (self.trailing_stop_fraction, self.benchmark_circuit_fraction)
        if (
            any(value is not None and not ZERO < value < ONE for value in extra)
            or not 10 <= self.benchmark_window_seconds <= 3600
            or not SUPPORTED_SYMBOL.fullmatch(self.benchmark_symbol)
        ):
            raise ValueError("Invalid trailing stop or benchmark circuit")
        if (
            self.quote_age <= timedelta(0)
            or self.simulated_latency < timedelta(0)
            or self.max_quantity <= ZERO
        ):
            raise ValueError("Invalid quote or quantity settings")


def _positive(value) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() and result > ZERO else None


def _limit_tick(price: Decimal, buying: bool) -> Decimal:
    quantum = Decimal("0.01") if price >= ONE else Decimal("0.0001")
    return price.quantize(quantum, rounding=ROUND_FLOOR if buying else ROUND_CEILING)


class PortfolioEngine:
    def __init__(
        self,
        ledger,
        quotes,
        broker: BrokerAdapter,
        *,
        account_ids: Iterable[str] | None = None,
        risk: RiskLimits | None = None,
        clock: SessionClock | None = None,
    ) -> None:
        self.ledger = ledger
        self.quotes = quotes
        self.broker = broker
        self.account_ids = frozenset(account_ids) if account_ids is not None else None
        self.risk = risk or RiskLimits()
        self.clock = clock or SessionClock()
        self.paused = False
        self.flatten_pending = False
        self._lock = asyncio.Lock()
        self._last_mark = {}
        self._benchmark_prices: deque[tuple[datetime, Decimal]] = deque()
        self._incident_day = None
        self._recorded_incidents = set()

    def set_paused(self, paused: bool) -> None:
        self.paused = paused

    def _accounts(self) -> list[Account]:
        return [account for account in self.ledger.list_open_accounts() if self._selected(account.account_id)]

    def _selected(self, account_id: str) -> bool:
        return self.account_ids is None or account_id in self.account_ids

    def _session(self, at: datetime) -> tuple[str, datetime | None]:
        local = at.astimezone(EASTERN)
        bounds = self._regular_bounds(at)
        if bounds is None:
            return "closed", None
        opening, closing = bounds
        if opening <= at < closing:
            return "regular", closing
        extended_end = closing + timedelta(hours=4)
        if time(4) <= local.time() and at < extended_end:
            return "extended", extended_end
        return "closed", None

    def _regular_bounds(self, at: datetime) -> tuple[datetime, datetime] | None:
        local = at.astimezone(EASTERN)
        label = local.date().isoformat()
        calendar = self.clock.calendar
        if not calendar.is_session(label):
            return None
        return utc(calendar.session_open(label).to_pydatetime()), utc(
            calendar.session_close(label).to_pydatetime()
        )

    def _close_phase(self, at: datetime) -> str:
        bounds = self._regular_bounds(at)
        if bounds is None or at < bounds[0]:
            return "off_session"
        remaining = bounds[1] - at
        if remaining <= timedelta(0):
            return "after_close"
        if remaining <= timedelta(minutes=self.risk.close_reduce_minutes):
            return "reduce"
        if remaining <= timedelta(minutes=self.risk.close_restrict_minutes):
            return "restrict"
        if remaining <= timedelta(minutes=self.risk.close_assessment_minutes):
            return "assessment"
        return "regular"

    def _leverage(self, at: datetime) -> Decimal:
        if self._close_phase(at) in {"regular", "assessment"}:
            return self.risk.intraday_leverage
        return self.risk.overnight_leverage

    def _rates(self, symbol: str, leverage: Decimal) -> tuple[Decimal, Decimal]:
        initial = max(ONE / leverage, self.risk.symbol_initial_margin.get(symbol, ZERO))
        maintenance = max(self.risk.maintenance_rate, self.risk.symbol_maintenance_margin.get(symbol, ZERO))
        return initial, min(ONE, maintenance * (ONE + self.risk.maintenance_buffer))

    def _requirements(self, notionals: dict[str, Decimal], leverage: Decimal) -> tuple[Decimal, Decimal]:
        initial = maintenance = ZERO
        for symbol, notional in notionals.items():
            first, ongoing = self._rates(symbol, leverage)
            initial += first * notional
            maintenance += ongoing * notional
        return initial, maintenance

    def _quote(self, symbol: str, now: datetime):
        value = self.quotes.fillable(symbol, now, self.risk.quote_age)
        if value is None:
            return None
        bid = _positive(value.bid)
        ask = _positive(value.ask)
        if bid is None or ask is None or ask < bid:
            return None
        return value, bid, ask

    def _marked_positions(self, account_id: str, at: datetime) -> tuple[list[Position], dict[str, Decimal]]:
        positions = self.ledger.positions(account_id)
        marks = {}
        for position in positions:
            quote = self._quote(position.symbol, at)
            if quote is not None:
                _, bid, ask = quote
                marks[position.symbol] = bid if position.quantity > ZERO else ask
        return positions, marks

    @staticmethod
    def _equity(account: Account, positions: list[Position], marks: dict[str, Decimal]) -> Decimal:
        return account.cash_usd + sum(
            (
                p.quantity
                * p.multiplier
                * (marks[p.symbol] - (p.average_cost if p.instrument_type == "synthetic_forward" else ZERO))
                for p in positions
            ),
            ZERO,
        )

    def _expiry(self, order: OrderRequest, now: datetime, session: str, close: datetime) -> datetime | None:
        if order.time_in_force != "day":
            return order.expires_at
        if order.extended_hours and session == "regular":
            close += timedelta(hours=4)
        return min(order.expires_at, close) if order.expires_at else close

    def _validate_shape(self, request: OrderRequest, now: datetime) -> None:
        quantity = request.quantity
        if (
            not quantity.is_finite()
            or not ZERO < abs(quantity) <= self.risk.max_quantity
            or quantity != quantity.quantize(QUANTITY_TICK)
            or not SUPPORTED_SYMBOL.fullmatch(request.symbol)
        ):
            raise ExecutionRejected("invalid_quantity_or_symbol")
        allowed = {"equity", "etf", "leveraged_etf"}
        if not self.broker.remote:
            allowed.add("synthetic_forward")
        if request.instrument_type not in allowed or request.multiplier != ONE:
            raise ExecutionRejected("instrument_or_multiplier_unsupported")
        if request.order_type not in {"market", "limit", "stop", "stop_limit"}:
            raise ExecutionRejected("unsupported_order_type")
        if request.order_type in {"limit", "stop_limit"} and _positive(request.limit_price) is None:
            raise ExecutionRejected("missing_limit_price")
        if request.order_type in {"stop", "stop_limit"} and _positive(request.stop_price) is None:
            raise ExecutionRejected("missing_stop_price")
        if request.order_type not in {"limit", "stop_limit"} and request.limit_price is not None:
            raise ExecutionRejected("unexpected_limit_price")
        if request.order_type not in {"stop", "stop_limit"} and request.stop_price is not None:
            raise ExecutionRejected("unexpected_stop_price")
        if request.extended_hours and (request.order_type != "limit" or request.time_in_force != "day"):
            raise ExecutionRejected("extended_hours_requires_day_limit")
        if request.time_in_force not in {"day", "gtc", "ioc", "fok"}:
            raise ExecutionRejected("unsupported_time_in_force")
        if utc(request.submitted_at) > now or request.expires_at and utc(request.expires_at) <= now:
            raise ExecutionRejected("order_outside_valid_time")

    def _check_exposure(
        self,
        request: OrderRequest,
        marks: dict[str, Decimal],
        positions: list[Position],
        equity: Decimal,
        price: Decimal,
        leverage: Decimal,
        *,
        exclude_order: str | None = None,
        cash_usd: Decimal | None = None,
    ) -> None:
        if equity <= ZERO:
            raise ExecutionRejected("nonpositive_equity")
        totals = {
            position.symbol: (
                abs(position.quantity) * position.multiplier * marks[position.symbol],
                position.sector,
            )
            for position in positions
        }
        purchases = ZERO
        for pending in self.ledger.orders(request.account_id, ACTIVE_STATUSES):
            if pending.order_id == exclude_order or pending.reduce_only:
                continue
            value, sector = totals.get(pending.symbol, (ZERO, pending.sector))
            totals[pending.symbol] = (
                value + abs(pending.remaining) * pending.price_hint * pending.multiplier,
                sector,
            )
            if pending.remaining > ZERO and pending.instrument_type != "synthetic_forward":
                purchases += pending.remaining * pending.price_hint * pending.multiplier
        existing, sector = totals.get(request.symbol, (ZERO, request.sector))
        new_value = existing + abs(request.quantity) * price * request.multiplier
        totals[request.symbol] = (new_value, sector)
        if new_value > self.risk.max_symbol * equity:
            raise ExecutionRejected("single_symbol_limit")
        if (
            sum((value for value, group in totals.values() if group == sector), ZERO)
            > self.risk.max_sector * equity
        ):
            raise ExecutionRejected("sector_limit")
        if sum((value for value, _ in totals.values()), ZERO) > leverage * equity:
            raise ExecutionRejected("maximum_gross_leverage")
        initial, maintenance = self._requirements(
            {symbol: value for symbol, (value, _) in totals.items()}, leverage
        )
        if initial > equity:
            raise ExecutionRejected("symbol_initial_margin")
        if maintenance > equity:
            raise ExecutionRejected("maintenance_margin_buffer")
        if self.risk.max_positions is not None and len(totals) > self.risk.max_positions:
            raise ExecutionRejected("maximum_positions")
        if self.risk.min_cash_fraction and cash_usd is not None:
            if request.quantity > ZERO and request.instrument_type != "synthetic_forward":
                purchases += request.quantity * price * request.multiplier
            restricted = sum(
                (
                    abs(p.quantity) * p.average_cost * p.multiplier
                    for p in positions
                    if p.quantity < ZERO and p.instrument_type != "synthetic_forward"
                ),
                ZERO,
            )
            if cash_usd - restricted - purchases < self.risk.min_cash_fraction * equity:
                raise ExecutionRejected("minimum_cash_buffer")

    def _wide_quote(self, bid: Decimal, ask: Decimal) -> bool:
        limit = self.risk.max_spread_fraction
        return limit is not None and (ask - bid) / ((bid + ask) / 2) > limit

    def _benchmark_circuit(self, now: datetime) -> str | None:
        threshold = self.risk.benchmark_circuit_fraction
        if threshold is None:
            return None
        current = self._quote(self.risk.benchmark_symbol, now)
        if current is None:
            return "benchmark_circuit_unready"
        quote, bid, ask = current
        mid = (bid + ask) / 2
        samples = self._benchmark_prices
        if not samples or quote.timestamp > samples[-1][0]:
            samples.append((quote.timestamp, mid))
        cutoff = quote.timestamp - timedelta(seconds=self.risk.benchmark_window_seconds)
        while len(samples) > 1 and samples[1][0] <= cutoff:
            samples.popleft()
        origin_at, origin = samples[0]
        if not timedelta(0) <= cutoff - origin_at <= self.risk.quote_age:
            return "benchmark_circuit_unready"
        return "benchmark_circuit" if abs(mid / origin - ONE) >= threshold else None

    async def submit(self, request: OrderRequest, now: datetime, fx) -> Order:
        async with self._lock:
            return await self._submit(request, utc(now), fx)

    async def _submit(self, request: OrderRequest, now: datetime, fx) -> Order:
        if not self._selected(request.account_id):
            raise ExecutionRejected("account_not_assigned_to_broker")
        try:
            existing = self.ledger.order(request.order_id)
        except KeyError:
            existing = None
        if existing is not None:
            if (existing.account_id, existing.symbol, existing.quantity) != (
                request.account_id,
                request.symbol,
                request.quantity,
            ):
                raise ExecutionRejected("client_order_id_conflict")
            return existing
        self._validate_shape(request, now)
        if (self.paused or self.flatten_pending) and not request.reduce_only:
            raise ExecutionRejected("execution_paused")
        circuit = self._benchmark_circuit(now) if not request.reduce_only else None
        if circuit:
            raise ExecutionRejected(circuit)
        if _positive(getattr(fx, "rate", fx)) is None:
            raise ExecutionRejected("fx_unavailable")
        session, closing = self._session(now)
        if closing is None or session == "extended" and not request.extended_hours:
            raise ExecutionRejected("outside_eligible_session")
        quote = self._quote(request.symbol, now)
        if quote is None:
            raise ExecutionRejected("realtime_quote_unavailable")
        _, bid, ask = quote
        if not request.reduce_only and self._wide_quote(bid, ask):
            raise ExecutionRejected("spread_circuit")
        try:
            account = self.ledger.account(request.account_id)
        except KeyError:
            raise ExecutionRejected("account_not_open") from None
        positions, marks = self._marked_positions(request.account_id, now)
        held = next((row.quantity for row in positions if row.symbol == request.symbol), ZERO)
        if request.reduce_only and (held * request.quantity >= ZERO or abs(request.quantity) > abs(held)):
            raise ExecutionRejected("reduce_only_size")
        if any(
            order.symbol == request.symbol
            for order in self.ledger.orders(request.account_id, ACTIVE_STATUSES)
        ):
            raise ExecutionRejected("symbol_has_pending_order")
        if not request.reduce_only and held * request.quantity < ZERO:
            raise ExecutionRejected("close_position_with_reduce_only_order")
        caps = await self.broker.capabilities(request.symbol)
        if not caps.tradable or caps.asset_class not in {"us_equity", "equity"}:
            raise ExecutionRejected("asset_not_tradeable")
        synthetic = request.instrument_type == "synthetic_forward"
        may_short = not request.reduce_only and request.quantity < ZERO and not synthetic
        whole = request.quantity == request.quantity.to_integral_value()
        if not whole and (not caps.fractionable or may_short):
            raise ExecutionRejected("fractional_order_not_supported")
        if may_short and not (caps.shortable and caps.easy_to_borrow and caps.marginable):
            raise ExecutionRejected("short_not_verified_easy_to_borrow")
        leverage = self._leverage(now) if caps.marginable or synthetic else ONE
        leverage = min(leverage, request.leverage)
        if leverage < ONE:
            raise ExecutionRejected("invalid_order_leverage")
        limit = request.limit_price
        if limit is not None:
            limit = _limit_tick(limit, request.quantity > ZERO)
        reference = ask if request.quantity > ZERO else bid
        risk_price = max(reference, limit or ZERO)
        if not request.reduce_only:
            if len(positions) != len(marks):
                raise ExecutionRejected("held_quotes_unavailable")
            equity = self._equity(account, positions, marks)
            previous = self.ledger.latest_mark(request.account_id)
            if (
                self.risk.max_drawdown is not None
                and previous
                and previous.drawdown >= self.risk.max_drawdown
            ):
                raise ExecutionRejected("maximum_drawdown")
            self._check_exposure(
                request, marks, positions, equity, risk_price, leverage, cash_usd=account.cash_usd
            )
        prepared = replace(
            request,
            submitted_at=now,
            price_hint=risk_price,
            limit_price=limit,
            leverage=leverage,
            expires_at=self._expiry(request, now, session, closing),
        )
        if self.broker.remote:
            prepared = replace(prepared, external_client_id=self.broker.client_order_id(request))
            await self.broker.verify_account(
                short=may_short, notional=abs(request.quantity) * reference, reducing=request.reduce_only
            )
        try:
            return self.ledger.reserve_order(prepared, prices=marks)
        except InsufficientBuyingPower:
            raise ExecutionRejected("insufficient_initial_margin") from None

    def _write_remote(self, order: Order, update: BrokerUpdate, now: datetime) -> None:
        quantity = abs(order.filled_quantity)
        if (
            update.updated_at > (update.received_at or now)
            or update.filled_quantity < quantity
            or update.filled_quantity > abs(order.quantity)
            or update.status == "filled"
            and update.filled_quantity != abs(order.quantity)
        ):
            raise BrokerUnavailable("broker_cumulative_fill_mismatch")
        now = max(now, update.updated_at)
        fill = None
        if update.filled_quantity > quantity:
            average = _positive(update.average_fill_price)
            if average is None:
                raise BrokerUnavailable("broker_fill_price_unavailable")
            increment = update.filled_quantity - quantity
            price = (average * update.filled_quantity - order.filled_notional / order.multiplier) / increment
            if price <= ZERO:
                raise BrokerUnavailable("broker_incremental_fill_price_invalid")
            signed = increment if order.quantity > ZERO else -increment
            fill_id = f"alpaca:{update.broker_order_id}:{update.filled_quantity.normalize()}"
            fill = fill_id, signed, price
        self.ledger.update_order_broker(
            order.order_id, update.broker_order_id, update.status, now, detail=update.replacement_id
        )
        if fill is not None:
            fill_id, signed, price = fill
            self.ledger.apply_fill(
                order.order_id,
                fill_id,
                signed,
                price,
                update.updated_at,
                allow_over_margin=True,
                allow_late=True,
                received_at=update.received_at or now,
            )
        status = TERMINAL_BROKER.get(update.status)
        if status:
            self.ledger.cancel_order(order.order_id, now, reason=f"alpaca_{update.status}", status=status)

    async def _cancel(self, order: Order, now: datetime, reason: str, *, expired: bool = False) -> None:
        if order.status not in ACTIVE_STATUSES:
            return
        if self.broker.remote and (order.broker_status or order.broker_order_id or order.broker_intent):
            self.ledger.set_order_remote_intent(order.order_id, "cancel_requested", now)
            update = await self.broker.cancel(order)
            if update is not None:
                self._write_remote(order, update, now)
                return
            if not order.broker_order_id:
                return  # A delayed remote response can still deliver the original request.
        self.ledger.cancel_order(
            order.order_id, now, reason=reason, status="expired" if expired else "canceled"
        )

    async def cancel(self, order_id: str, now: datetime, reason: str = "operator") -> bool:
        async with self._lock:
            try:
                order = self.ledger.order(order_id)
            except KeyError:
                return False
            if not self._selected(order.account_id):
                return False
            await self._cancel(order, utc(now), reason)
            return True

    async def cancel_all(self, now: datetime) -> int:
        async with self._lock:
            return await self._cancel_all(utc(now), "operator")

    async def _cancel_all(self, now: datetime, reason: str) -> int:
        count = 0
        for account in self._accounts():
            for order in self.ledger.orders(account.account_id, ACTIVE_STATUSES):
                await self._cancel(order, now, reason)
                count += 1
        return count

    async def flatten(self, now: datetime) -> int:
        async with self._lock:
            self.flatten_pending = True
            return await self._cancel_all(utc(now), "operator_flatten")

    async def _remote(self, order: Order, now: datetime, fx) -> None:
        if order.cancel_requested:
            await self._cancel(order, now, "cancel_pending")
            return
        update = await self.broker.reconcile(order) if order.broker_order_id or order.broker_intent else None
        if update is not None:
            self._write_remote(order, update, now)
            order = self.ledger.order(order.order_id)
            if update.status == "replaced":
                raise BrokerUnavailable("broker_replacement_requires_reconciliation")
        if order.status not in ACTIVE_STATUSES:
            return
        if order.expires_at and now >= order.expires_at:
            await self._cancel(order, now, "time_in_force", expired=True)
            return
        if (self.paused or self.flatten_pending) and not order.reduce_only:
            await self._cancel(order, now, "operator_pause")
            return
        current = self._eligible(order, now)
        if update is not None or fx is None or current is None:
            return
        started = wall_time.monotonic()
        positions = self.ledger.positions(order.account_id)
        held = next((position.quantity for position in positions if position.symbol == order.symbol), ZERO)
        await self.broker.verify_position(order.symbol, held)
        now += timedelta(seconds=wall_time.monotonic() - started)
        current = self._eligible(order, now)
        if current is None or self.paused and not order.reduce_only:
            return
        _, bid, ask = current
        if not self._remaining_risk(order, now, ask if order.quantity > ZERO else bid):
            return
        self.ledger.set_order_remote_intent(order.order_id, "submit_intent", now)
        try:
            submitted = await self.broker.submit(order)
        except BrokerRejected as exc:
            self.ledger.cancel_order(order.order_id, now, reason=str(exc), status="rejected")
        except BrokerUnavailable:
            self.ledger.set_order_remote_intent(order.order_id, "submit_unknown", now)
            raise
        else:
            self._write_remote(order, submitted, now)

    def _eligible(self, order: Order, now: datetime):
        session, _ = self._session(now)
        if session == "closed" or session == "extended" and not order.extended_hours:
            return None
        quote_info = self._quote(order.symbol, now)
        effective = order.submitted_at + self.risk.simulated_latency
        if quote_info is None or now < effective:
            return None
        quote, bid, ask = quote_info
        if quote.timestamp < effective or quote.received_at < effective:
            return None
        if not order.reduce_only and self._wide_quote(bid, ask):
            return None
        if not order.reduce_only and self._benchmark_circuit(now):
            return None
        return quote_info

    def _remaining_risk(self, order: Order, now: datetime, price: Decimal) -> bool:
        if order.reduce_only:
            return True
        account = self.ledger.account(order.account_id)
        positions, marks = self._marked_positions(order.account_id, now)
        if len(positions) != len(marks):
            return False
        equity = self._equity(account, positions, marks)
        try:
            self._check_exposure(
                replace(order, quantity=order.remaining),
                marks,
                positions,
                equity,
                max(price, order.price_hint),
                min(order.leverage, self._leverage(now)),
                exclude_order=order.order_id,
                cash_usd=account.cash_usd,
            )
        except ExecutionRejected as exc:
            if not self.broker.remote or not (order.broker_order_id or order.broker_intent):
                self.ledger.cancel_order(order.order_id, now, reason=str(exc), status="rejected")
            return False
        return True

    def _shadow(self, order: Order, now: datetime, fx) -> bool:
        if order.expires_at and now >= order.expires_at:
            self.ledger.cancel_order(order.order_id, now, reason="time_in_force", status="expired")
            return False
        if fx is None or (self.paused or self.flatten_pending) and not order.reduce_only:
            return False
        value = self._eligible(order, now)
        if value is None:
            return False
        quote, bid, ask = value
        buy = order.quantity > ZERO
        if order.stop_price is not None and order.triggered_at is None:
            if buy and ask < order.stop_price or not buy and bid > order.stop_price:
                return False
            self.ledger.update_order_trigger(order.order_id, now)
        price = self.broker.candidate(order, bid, ask)
        if price is None:
            if order.time_in_force in {"ioc", "fok"}:
                self.ledger.cancel_order(order.order_id, now, reason="unmarketable_at_first_quote")
            return False
        if not self._remaining_risk(order, now, price):
            return False
        quantity = abs(order.remaining)
        if order.reduce_only:
            held = next(
                (p.quantity for p in self.ledger.positions(order.account_id) if p.symbol == order.symbol),
                ZERO,
            )
            if held * order.quantity >= ZERO:
                self.ledger.cancel_order(order.order_id, now, reason="position_already_closed")
                return False
            quantity = min(quantity, abs(held))
        source_time = getattr(quote, "timestamp_ns", None) or quote.timestamp.isoformat()
        bucket = hashlib.sha256(f"{order.symbol}|{source_time}|{buy}".encode()).hexdigest()[:28]
        prefix = f"shadow:{bucket}:"
        identifier = prefix + hashlib.sha256(order.order_id.encode()).hexdigest()[:24]
        if not self.broker.ideal:
            available = _positive(quote.ask_size if buy else quote.bid_size) or ZERO
            used = self.ledger.used_fill_quantity(order.account_id, prefix)
            capacity = max(ZERO, available - used)
            if order.time_in_force == "fok" and quantity > capacity:
                self.ledger.cancel_order(order.order_id, now, reason="insufficient_displayed_liquidity")
                return False
            quantity = min(quantity, capacity)
        if quantity <= ZERO:
            if order.time_in_force == "ioc":
                self.ledger.cancel_order(order.order_id, now, reason="no_displayed_liquidity")
            return False
        signed = quantity if buy else -quantity
        try:
            self.ledger.apply_fill(
                order.order_id,
                identifier,
                signed,
                price,
                now,
                commission=quantity * self.broker.commission_per_share,
                reference_price=(bid + ask) / 2,
            )
        except InsufficientBuyingPower:
            self.ledger.cancel_order(
                order.order_id, now, reason="insufficient_initial_margin", status="rejected"
            )
            return False
        if order.time_in_force == "ioc" and quantity < abs(order.remaining):
            self.ledger.cancel_order(order.order_id, now, reason="ioc_remaining")
        return True

    async def _forced(
        self,
        account: Account,
        positions: list[Position],
        now: datetime,
        fx,
        reason: str,
        *,
        all_symbols: bool = True,
    ) -> None:
        active = self.ledger.orders(account.account_id, ACTIVE_STATUSES)
        symbols = {position.symbol for position in positions}
        for order in active:
            if not order.reduce_only and (all_symbols or order.symbol in symbols):
                await self._cancel(order, now, reason)
        session, _ = self._session(now)
        if session == "closed":
            return
        for position in positions:
            quote = self._quote(position.symbol, now)
            if quote is None:
                continue
            _, bid, ask = quote
            extended = session == "extended"
            side = ask if position.quantity < ZERO else bid
            fingerprint = f"{account.account_id}|{position.symbol}|{reason}|{now.isoformat()}"
            identifier = "risk-" + hashlib.sha256(fingerprint.encode()).hexdigest()[:38]
            try:
                await self._submit(
                    OrderRequest(
                        identifier,
                        account.account_id,
                        position.symbol,
                        -position.quantity,
                        "limit" if extended else "market",
                        now,
                        side,
                        limit_price=side if extended else None,
                        extended_hours=extended,
                        sector=position.sector,
                        instrument_type=position.instrument_type,
                        reduce_only=True,
                        reason=reason,
                        strategy_version="execution-risk-v1",
                    ),
                    now,
                    fx,
                )
            except (ExecutionRejected, BrokerRejected, BrokerUnavailable):
                continue

    def _exits(self, account_id: str, now: datetime, marks: dict[str, Decimal]) -> dict[str, str]:
        if not marks:
            return {}
        lots = self.ledger.lots(account_id)
        exiting = {}
        for lot in lots:
            price = marks.get(lot.symbol)
            if price is None:
                continue
            fill = self.ledger.fill_by_id(account_id, lot.lot_id)
            if fill is None:
                continue
            entry = self.ledger.order(fill.order_id)
            if entry.stop_loss_pct is not None:
                move = (price / lot.cost - ONE) * (ONE if lot.quantity > ZERO else -ONE)
                if move <= -entry.stop_loss_pct / 100:
                    exiting[lot.symbol] = "protective_stop"
                    continue
            trail = self.risk.trailing_stop_fraction
            if trail is not None:
                long = lot.quantity > ZERO
                ratio = price / lot.cost
                favorable = self.ledger.trail_watermark(account_id, lot.lot_id, ratio, long=long)
                crossed = ratio <= favorable * (ONE - trail) if long else ratio >= favorable * (ONE + trail)
                if crossed:
                    exiting[lot.symbol] = "trailing_stop"
                    continue
            if entry.hold_until is not None and now >= entry.hold_until:
                exiting.setdefault(lot.symbol, "holding_horizon_expired")
        return exiting

    def _notionals(self, positions: list[Position], marks: dict[str, Decimal]) -> dict[str, Decimal]:
        return {
            position.symbol: abs(position.quantity) * position.multiplier * marks[position.symbol]
            for position in positions
            if position.symbol in marks
        }

    def _pending_notionals(
        self, account_id: str, now: datetime, notionals: dict[str, Decimal]
    ) -> dict[str, Decimal]:
        projected = notionals.copy()
        for order in self.ledger.orders(account_id, ACTIVE_STATUSES):
            if order.reduce_only:
                continue
            quote = self._quote(order.symbol, now)
            bound = order.price_hint if quote is None else max(order.price_hint, quote[2])
            projected[order.symbol] = (
                projected.get(order.symbol, ZERO) + abs(order.remaining) * order.multiplier * bound
            )
        return projected

    def _reduction_plan(
        self,
        positions: list[Position],
        marks: dict[str, Decimal],
        equity: Decimal,
        target: Decimal,
    ) -> list[Position]:
        if equity <= ZERO:
            return positions
        notionals = self._notionals(positions, marks)
        initial, maintenance = self._requirements(notionals, target)
        gross = sum(notionals.values(), ZERO)
        plan = []
        eligible = sorted(
            (p for p in positions if p.symbol in marks),
            key=lambda p: (-max(self._rates(p.symbol, target)), -notionals[p.symbol], p.symbol),
        )
        for position in eligible:
            first, ongoing = self._rates(position.symbol, target)
            need = max(gross - equity * target, (initial - equity) / first, (maintenance - equity) / ongoing)
            if need <= ZERO:
                break
            unit = marks[position.symbol] * position.multiplier
            increment = ONE if position.quantity == position.quantity.to_integral_value() else QUANTITY_TICK
            units = (need / unit).quantize(increment, rounding=ROUND_CEILING)
            units = min(abs(position.quantity), units)
            plan.append(replace(position, quantity=units if position.quantity > ZERO else -units))
            released = units * unit
            gross -= released
            initial -= released * first
            maintenance -= released * ongoing
        return plan

    def _incident(self, account_id: str, kind: str, now: datetime, details: dict) -> None:
        recorder = getattr(self.ledger, "record_risk_event", None)
        if recorder:
            session_date = now.astimezone(EASTERN).date().isoformat()
            if self._incident_day != session_date:
                self._incident_day = session_date
                self._recorded_incidents.clear()
            key = (account_id, kind)
            if key not in self._recorded_incidents:
                recorder(account_id, f"{kind}:{session_date}", now, kind, details)
                self._recorded_incidents.add(key)

    def _opening_gap(self, account: Account, now: datetime, equity: Decimal) -> Decimal | None:
        bounds = self._regular_bounds(now)
        if not bounds or not bounds[0] <= now <= bounds[0] + timedelta(minutes=5):
            return None
        previous_close = self.clock.previous_close(now)
        baseline = self.ledger.latest_mark(account.account_id, as_of=previous_close)
        if (
            baseline is None
            or baseline.equity_usd <= ZERO
            or not baseline.gross_exposure_usd
            or previous_close - baseline.at > timedelta(minutes=3)
            or baseline.cash_usd != account.cash_usd
        ):
            return None
        fills = self.ledger.fills(account.account_id, limit=1)
        if fills and fills[0].at > baseline.at:
            return None
        gap = equity / baseline.equity_usd - ONE
        self._incident(
            account.account_id,
            "opening_gap",
            now,
            {"return_usd": gap, "baseline_at": baseline.at.isoformat()},
        )
        return gap

    async def tick(self, now: datetime, fx) -> dict:
        now = utc(now)
        rate = _positive(getattr(fx, "rate", fx))
        effective_fx = fx if rate is not None else None
        async with self._lock:
            fills = 0
            statuses = {}
            risks = {}
            flatten_has_positions = False
            phase, leverage = self._close_phase(now), self._leverage(now)
            overnight = self.risk.overnight_leverage
            bounds = self._regular_bounds(now)
            regular_close = bounds[1] if bounds and now < bounds[1] else None
            circuit = self._benchmark_circuit(now)
            for account in self._accounts():
                positions, marks = self._marked_positions(account.account_id, now)
                flatten_has_positions |= bool(positions)
                complete = len(positions) == len(marks)
                reason = "operator_flatten" if self.flatten_pending else None
                reduction = positions
                notionals = self._notionals(positions, marks)
                gross = sum(notionals.values(), ZERO)
                information = {
                    "phase": phase,
                    "leverage_cap": leverage,
                    "overnight_cap": overnight,
                    "regular_close": regular_close,
                    "missing_quotes": sorted({p.symbol for p in positions} - marks.keys()),
                    "gross_exposure_usd": gross if complete else None,
                }
                risks[account.account_id] = information
                if circuit:
                    information["benchmark_guard"] = circuit
                    if circuit == "benchmark_circuit":
                        self._incident(account.account_id, circuit, now, information.copy())
                    for pending in self.ledger.orders(account.account_id, ACTIVE_STATUSES):
                        if not pending.reduce_only and pending.broker_order_id:
                            await self._cancel(pending, now, circuit)
                if complete and effective_fx is not None:
                    equity = self._equity(account, positions, marks)
                    previous = self.ledger.latest_mark(account.account_id)
                    initial, maintenance = self._requirements(notionals, leverage)
                    current_initial, _ = self._requirements(notionals, self.risk.intraday_leverage)
                    overnight_initial, overnight_maintenance = self._requirements(notionals, overnight)
                    projected = self._pending_notionals(account.account_id, now, notionals)
                    projected_initial, projected_maint = self._requirements(projected, overnight)
                    projected_intraday, _ = self._requirements(projected, self.risk.intraday_leverage)
                    projected_gross = sum(projected.values(), ZERO)
                    typical_initial, typical_maintenance = self._rates("", self.risk.intraday_leverage)
                    _, overnight_typical_maintenance = self._rates("", overnight)
                    intraday_power = min(
                        equity * self.risk.intraday_leverage - projected_gross,
                        (equity - projected_intraday) / typical_initial,
                        (equity - projected_maint) / typical_maintenance,
                    )
                    overnight_power = min(
                        equity * overnight - projected_gross,
                        (equity - projected_initial) * overnight,
                        (equity - projected_maint) / overnight_typical_maintenance,
                    )
                    effective_overnight = max(overnight_initial, overnight_maintenance)
                    projected_overnight = max(projected_initial, projected_maint)
                    overnight_shortfall = max(ZERO, effective_overnight - equity)
                    information.update(
                        equity_usd=equity,
                        intraday_buying_power_usd=max(ZERO, intraday_power),
                        overnight_buying_power_usd=max(ZERO, overnight_power),
                        maintenance_utilization=maintenance / equity if equity > ZERO else None,
                        initial_margin_required_usd=initial,
                        maintenance_required_usd=maintenance,
                        overnight_margin_shortfall_usd=overnight_shortfall,
                        projected_overnight_shortfall_usd=max(ZERO, projected_overnight - equity),
                    )
                    gap = self._opening_gap(account, now, equity) if positions else None
                    if gap is not None:
                        information["opening_gap_usd_return"] = gap
                    if (
                        phase in {"restrict", "reduce", "after_close", "off_session"}
                        and projected_overnight > equity
                    ):
                        for pending in self.ledger.orders(account.account_id, ACTIVE_STATUSES):
                            if not pending.reduce_only:
                                await self._cancel(pending, now, "overnight_pending_exposure")
                    immediate = (
                        "negative_equity"
                        if equity <= ZERO and positions
                        else "maintenance_margin"
                        if maintenance > equity and positions
                        else "intraday_margin"
                        if current_initial > equity and positions
                        else None
                    )
                    if reason is None and immediate is not None:
                        reason = immediate
                        if equity > ZERO:
                            target = (
                                self.risk.intraday_leverage
                                if phase in {"regular", "assessment", "restrict"}
                                else overnight
                            )
                            reduction = self._reduction_plan(positions, marks, equity, target)
                    elif (
                        reason is None
                        and phase in {"reduce", "after_close", "off_session"}
                        and overnight_shortfall
                        and positions
                    ):
                        reason = "overnight_leverage"
                        reduction = self._reduction_plan(positions, marks, equity, overnight)
                    elif (
                        reason is None
                        and positions
                        and previous
                        and self.risk.max_drawdown is not None
                        and equity * rate < previous.high_water_equity_cny * (ONE - self.risk.max_drawdown)
                    ):
                        reason = "maximum_drawdown"
                    minute = int(now.timestamp()) // 60
                    if self._last_mark.get(account.account_id) != minute:
                        self.ledger.mark(
                            account.account_id,
                            marks,
                            rate,
                            now,
                            mark_id=f"minute:{account.account_id}:{minute}",
                            leverage=leverage,
                            initial_margin_rate=initial / gross if gross else None,
                            maintenance_rate=maintenance / gross if gross else self.risk.maintenance_rate,
                            fx_source=getattr(fx, "source", None),
                            source_url=getattr(fx, "source_url", None),
                            fx_observed_at=getattr(fx, "timestamp", None),
                        )
                        self._last_mark[account.account_id] = minute
                    if immediate in {"negative_equity", "maintenance_margin"}:
                        self._incident(account.account_id, immediate, now, information.copy())
                elif phase in {"restrict", "reduce", "after_close"}:
                    for pending in self.ledger.orders(account.account_id, ACTIVE_STATUSES):
                        if not pending.reduce_only:
                            await self._cancel(pending, now, "unverified_overnight_exposure")
                if phase == "after_close" and (
                    positions or self.ledger.orders(account.account_id, ACTIVE_STATUSES)
                ):
                    violation = (
                        "unverified_close_missing_quotes"
                        if not complete
                        else "unverified_close_missing_fx"
                        if effective_fx is None
                        else "unresolved_overnight_violation"
                        if information.get("projected_overnight_shortfall_usd", ZERO) > ZERO
                        else None
                    )
                    if violation:
                        information["close_violation"] = violation
                        self._incident(account.account_id, violation, now, information.copy())
                if reason and effective_fx is not None:
                    await self._forced(account, reduction, now, effective_fx, reason)
                elif effective_fx is not None:
                    exits = self._exits(account.account_id, now, marks)
                    for exit_reason in set(exits.values()):
                        selected = [
                            position for position in positions if exits.get(position.symbol) == exit_reason
                        ]
                        await self._forced(
                            account, selected, now, effective_fx, exit_reason, all_symbols=False
                        )
                statuses[account.account_id] = (
                    information.get("close_violation")
                    or reason
                    or ("quotes_unavailable" if not complete else "ready")
                )
                for order in self.ledger.orders(account.account_id, ACTIVE_STATUSES):
                    if self.broker.remote:
                        try:
                            await self._remote(order, now, effective_fx)
                        except (BrokerRejected, BrokerUnavailable) as exc:
                            statuses[account.account_id] = str(exc)
                    else:
                        fills += int(self._shadow(order, now, effective_fx))
            if (
                self.flatten_pending
                and not flatten_has_positions
                and not any(
                    self.ledger.orders(account.account_id, ACTIVE_STATUSES) for account in self._accounts()
                )
            ):
                self.flatten_pending = False
            return {
                "shadow_fills": fills,
                "accounts": statuses,
                "risk": risks,
                "flatten_pending": self.flatten_pending,
            }
