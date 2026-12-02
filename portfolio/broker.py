from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

from .types import ONE, ZERO, Order, OrderRequest

PAPER_ENDPOINT = "https://paper-api.alpaca.markets"


class BrokerUnavailable(RuntimeError):
    """The broker result is unknown. Reconcile the existing client ID before sending again."""


class BrokerRejected(RuntimeError):
    """A broker capability or order validation definitively rejected the request."""


@dataclass(frozen=True, slots=True)
class AssetCapabilities:
    tradable: bool = True
    marginable: bool = False
    shortable: bool = False
    easy_to_borrow: bool = False
    fractionable: bool = True
    asset_class: str = "us_equity"
    attributes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BrokerUpdate:
    broker_order_id: str
    status: str
    filled_quantity: Decimal
    average_fill_price: Decimal | None
    updated_at: datetime
    replacement_id: str | None = None
    received_at: datetime | None = None


class BrokerAdapter(Protocol):
    remote: bool

    async def capabilities(self, symbol: str) -> AssetCapabilities: ...


def _value(value):
    return getattr(value, "value", value)


def _asset(value) -> AssetCapabilities:
    return AssetCapabilities(
        tradable=getattr(value, "tradable", False) is True,
        marginable=getattr(value, "marginable", False) is True,
        shortable=getattr(value, "shortable", False) is True,
        easy_to_borrow=getattr(value, "easy_to_borrow", False) is True,
        fractionable=getattr(value, "fractionable", False) is True,
        asset_class=str(_value(getattr(value, "asset_class", "us_equity"))),
        attributes=tuple(getattr(value, "attributes", ()) or ()),
    )


class ShadowBroker:
    remote = False

    def __init__(
        self,
        *,
        ideal: bool = False,
        assets=None,
        slippage_bps: Decimal = Decimal(1),
        commission_per_share: Decimal = ZERO,
    ) -> None:
        if not ZERO <= slippage_bps <= Decimal(100) or commission_per_share < ZERO:
            raise ValueError("Invalid shadow execution costs")
        self.ideal = ideal
        self.assets = assets
        self.slippage_bps = ZERO if ideal else slippage_bps
        self.commission_per_share = ZERO if ideal else commission_per_share

    async def capabilities(self, symbol: str) -> AssetCapabilities:
        if self.assets is None:
            return AssetCapabilities()
        value = await self.assets.get(symbol)
        if value is None:
            raise BrokerUnavailable("asset_metadata_unavailable")
        return _asset(value)

    def candidate(self, request: OrderRequest, bid: Decimal, ask: Decimal) -> Decimal | None:
        buy = request.quantity > ZERO
        marketable_price = ask if buy else bid
        limit = request.limit_price
        if limit is not None and (buy and marketable_price > limit or not buy and marketable_price < limit):
            return None
        if self.ideal:
            return (bid + ask) / 2
        slip = self.slippage_bps / Decimal(10000)
        price = marketable_price * (ONE + slip if buy else ONE - slip)
        if limit is not None:
            return min(price, limit) if buy else max(price, limit)
        return price


class AlpacaPaperBroker:
    """Alpaca paper equities only. The runtime never accepts a live host or account switch."""

    remote = True

    def __init__(self, api_key: str, api_secret: str, *, client=None) -> None:
        if client is None:
            from alpaca.trading.client import TradingClient

            if not api_key or not api_secret:
                raise ValueError("Alpaca paper credentials are required")
            client = TradingClient(api_key, api_secret, paper=True, url_override=PAPER_ENDPOINT)
        self.client = client

    async def _call(self, name: str, *args):
        from alpaca.common.exceptions import APIError
        from requests import RequestException

        try:
            async with asyncio.timeout(12):
                return await asyncio.to_thread(getattr(self.client, name), *args)
        except APIError:
            raise
        except (OSError, TimeoutError, RequestException, ValueError):
            raise BrokerUnavailable(f"alpaca_{name}_unavailable") from None

    async def capabilities(self, symbol: str) -> AssetCapabilities:
        from alpaca.common.exceptions import APIError

        try:
            return _asset(await self._call("get_asset", symbol))
        except APIError as exc:
            if exc.status_code == 404:
                raise BrokerRejected("alpaca_asset_not_found") from None
            raise BrokerUnavailable("alpaca_asset_unavailable") from None

    async def account_identity(self) -> str:
        from alpaca.common.exceptions import APIError

        try:
            account = await self._call("get_account")
        except APIError:
            raise BrokerUnavailable("alpaca_paper_account_unavailable") from None
        identity = str(getattr(account, "id", "") or "")
        if not identity:
            raise BrokerUnavailable("alpaca_paper_account_identity_missing")
        return hashlib.sha256(identity.encode()).hexdigest()

    async def snapshot_inventory(self) -> tuple[dict[str, Decimal], set[str]]:
        from alpaca.common.exceptions import APIError
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        try:
            positions, orders = await asyncio.gather(
                self._call("get_all_positions"),
                self._call("get_orders", GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)),
            )
        except APIError:
            raise BrokerUnavailable("alpaca_paper_inventory_unavailable") from None
        if len(orders) >= 500:
            raise BrokerUnavailable("alpaca_open_order_snapshot_incomplete")
        inventory = {position.symbol: self._position_quantity(position) for position in positions}
        if any(not value.is_finite() for value in inventory.values()):
            raise BrokerUnavailable("alpaca_paper_position_invalid")
        return {symbol: qty for symbol, qty in inventory.items() if qty}, {str(order.client_order_id) for order in orders}

    @staticmethod
    def _position_quantity(position) -> Decimal:
        remote = Decimal(str(position.qty))
        return -abs(remote) if _value(position.side) == "short" else remote

    async def verify_account(self, *, short: bool, notional: Decimal, reducing: bool) -> None:
        from alpaca.common.exceptions import APIError

        try:
            account = await self._call("get_account")
        except APIError:
            raise BrokerUnavailable("alpaca_paper_account_unavailable") from None
        if (
            str(_value(getattr(account, "status", ""))).upper() != "ACTIVE"
            or getattr(account, "trading_blocked", True) is not False
            or getattr(account, "account_blocked", True) is not False
        ):
            raise BrokerRejected("alpaca_paper_account_blocked")
        if short and getattr(account, "shorting_enabled", False) is not True:
            raise BrokerRejected("alpaca_paper_account_no_shorting")
        if not reducing:
            buying_power = Decimal(str(getattr(account, "buying_power", "0") or "0"))
            if not buying_power.is_finite() or buying_power < notional:
                raise BrokerRejected("alpaca_paper_buying_power")

    async def verify_position(self, symbol: str, expected: Decimal) -> None:
        from alpaca.common.exceptions import APIError

        try:
            position = await self._call("get_open_position", symbol)
        except APIError as exc:
            if exc.status_code != 404:
                raise BrokerUnavailable("alpaca_position_unavailable") from None
            remote = ZERO
        else:
            remote = self._position_quantity(position)
        if not remote.is_finite() or remote != expected:
            raise BrokerUnavailable("alpaca_position_differs_from_local_paper_ledger")

    @staticmethod
    def client_order_id(request: OrderRequest) -> str:
        return "tae-" + hashlib.sha256(f"{request.account_id}\0{request.order_id}".encode()).hexdigest()[:40]

    @staticmethod
    def _update(order) -> BrokerUpdate:
        quantity = Decimal(order.filled_qty or "0")
        price = Decimal(order.filled_avg_price) if order.filled_avg_price is not None else None
        timestamp = order.filled_at or order.updated_at or order.submitted_at or order.created_at
        if timestamp is None or timestamp.utcoffset() is None or not quantity.is_finite() or quantity < ZERO:
            raise BrokerUnavailable("alpaca_order_state_invalid")
        replacement = getattr(order, "replaced_by", None)
        return BrokerUpdate(
            str(order.id),
            str(_value(order.status)),
            quantity,
            price,
            timestamp.astimezone(UTC),
            str(replacement) if replacement else None,
            datetime.now(UTC),
        )

    async def reconcile(self, order: Order) -> BrokerUpdate | None:
        from alpaca.common.exceptions import APIError

        try:
            if order.broker_order_id:
                remote = await self._call("get_order_by_id", order.broker_order_id)
            else:
                remote = await self._call("get_order_by_client_id", self.client_order_id(order))
        except APIError as exc:
            if exc.status_code == 404 and not order.broker_order_id:
                return None
            raise BrokerUnavailable("alpaca_reconciliation_unavailable") from None
        return self._update(remote)

    @staticmethod
    def _request(order: Order):
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import (
            LimitOrderRequest,
            MarketOrderRequest,
            StopLimitOrderRequest,
            StopOrderRequest,
        )

        params = {
            "symbol": order.symbol,
            "qty": float(abs(order.quantity)),
            "side": OrderSide.BUY if order.quantity > ZERO else OrderSide.SELL,
            "time_in_force": TimeInForce(order.time_in_force),
            "extended_hours": order.extended_hours,
            "client_order_id": AlpacaPaperBroker.client_order_id(order),
        }
        if order.order_type == "market":
            return MarketOrderRequest(**params)
        if order.order_type == "limit":
            return LimitOrderRequest(**params, limit_price=float(order.limit_price))
        if order.order_type == "stop":
            return StopOrderRequest(**params, stop_price=float(order.stop_price))
        if order.order_type == "stop_limit":
            return StopLimitOrderRequest(
                **params, stop_price=float(order.stop_price), limit_price=float(order.limit_price)
            )
        raise BrokerRejected("unsupported_order_type")

    async def submit(self, order: Order) -> BrokerUpdate:
        from alpaca.common.exceptions import APIError

        existing = await self.reconcile(order)
        if existing is not None:
            return existing
        try:
            remote = await self._call("submit_order", self._request(order))
        except APIError as exc:
            # Alpaca can reject a duplicate client ID with 422 after a previous request reached it.
            if exc.status_code in {400, 403, 422}:
                existing = await self.reconcile(order)
                if existing is not None:
                    return existing
                raise BrokerRejected("alpaca_paper_order_rejected") from None
            raise BrokerUnavailable("alpaca_paper_order_unknown") from None
        return self._update(remote)

    async def cancel(self, order: Order) -> BrokerUpdate | None:
        from alpaca.common.exceptions import APIError

        update = await self.reconcile(order)
        if update is None or update.status in {
            "filled",
            "canceled",
            "cancelled",
            "rejected",
            "expired",
            "replaced",
        }:
            return update
        try:
            await self._call("cancel_order_by_id", update.broker_order_id)
        except APIError as exc:
            if exc.status_code not in {404, 422}:
                raise BrokerUnavailable("alpaca_cancel_unknown") from None
        return await self.reconcile(order)
