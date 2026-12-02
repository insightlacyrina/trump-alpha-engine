"""Durable local portfolio accounting with FIFO lots and idempotent execution."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from threading import RLock
from typing import Any
from zoneinfo import ZoneInfo

from .performance import PerformanceDay, PerformancePoint, day_bounds, market_day
from .types import (
    ACTIVE_STATUSES,
    ONE,
    QUANTITY_STEP,
    STARTING_CAPITAL_CNY,
    TERMINAL_STATUSES,
    ZERO,
    Account,
    CurrencyConversion,
    Fill,
    Financing,
    JournalEntry,
    Lot,
    NetWorth,
    Order,
    OrderRequest,
    Position,
)

_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,19}\Z")
_EASTERN = ZoneInfo("America/New_York")
_DERIVATIVES = frozenset(
    {
        "derivative",
        "synthetic_derivative",
        "synthetic",
        "synthetic_forward",
        "cfd",
        "future",
        "futures",
    }
)
_SPLIT_EXEMPT = _DERIVATIVES - {"synthetic_forward"}
_SCHEMA_VERSION = 7
_SCHEMA = """
CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY, kind TEXT NOT NULL, opened_at TEXT NOT NULL,
    initial_cny TEXT NOT NULL, initial_usd TEXT NOT NULL, initial_fx_cny_per_usd TEXT NOT NULL,
    initial_fx_source TEXT, initial_fx_observed_at TEXT NOT NULL, cash_usd TEXT NOT NULL
);
CREATE TABLE orders (
    order_id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts, symbol TEXT NOT NULL,
    submitted_at TEXT NOT NULL, request TEXT NOT NULL, status TEXT NOT NULL CHECK (
        status IN ('pending','partially_filled','filled','canceled','expired','rejected')
    ),
    filled_quantity TEXT NOT NULL DEFAULT '0', filled_notional TEXT NOT NULL DEFAULT '0',
    reserved_usd TEXT NOT NULL DEFAULT '0', updated_at TEXT NOT NULL,
    broker_order_id TEXT, broker_status TEXT, status_reason TEXT, triggered_at TEXT, external_client_id TEXT,
    UNIQUE (account_id, broker_order_id), UNIQUE (account_id, external_client_id)
);
CREATE INDEX orders_account ON orders (account_id, status, submitted_at);
CREATE TABLE lots (
    account_id TEXT NOT NULL REFERENCES accounts, symbol TEXT NOT NULL, lot_id TEXT NOT NULL,
    opened_at TEXT NOT NULL, quantity TEXT NOT NULL, cost TEXT NOT NULL, instrument_type TEXT NOT NULL,
    multiplier TEXT NOT NULL, sector TEXT, PRIMARY KEY (account_id, lot_id)
);
CREATE INDEX lots_symbol ON lots (account_id, symbol, opened_at, lot_id);
CREATE TABLE fills (
    seq INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts, fill_id TEXT NOT NULL,
    order_id TEXT NOT NULL REFERENCES orders, symbol TEXT NOT NULL, quantity TEXT NOT NULL, price TEXT NOT NULL,
    at TEXT NOT NULL, commission TEXT NOT NULL, slippage_usd TEXT NOT NULL, realized_pnl_usd TEXT NOT NULL,
    UNIQUE (account_id, fill_id)
);
CREATE INDEX fills_by_order ON fills (account_id, order_id, at);
CREATE TABLE journal (
    seq INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts, entry_id TEXT NOT NULL,
    at TEXT NOT NULL, category TEXT NOT NULL, symbol TEXT, cash_delta_usd TEXT NOT NULL, details TEXT NOT NULL,
    UNIQUE (account_id, entry_id)
);
CREATE INDEX journal_by_account ON journal (account_id, at, seq);
CREATE TABLE marks (
    account_id TEXT NOT NULL REFERENCES accounts, mark_id TEXT NOT NULL, at TEXT NOT NULL,
    data TEXT NOT NULL, prices TEXT NOT NULL, PRIMARY KEY (account_id, mark_id)
);
CREATE INDEX marks_by_account ON marks (account_id, at, mark_id);
CREATE TABLE financing (
    account_id TEXT NOT NULL REFERENCES accounts, day TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (account_id, day)
);
"""


class PortfolioError(ValueError):
    """A request violates a portfolio accounting constraint."""


class InsufficientBuyingPower(PortfolioError):
    """The order would exceed the account's available initial margin."""


def _decimal(value: Any, field: str = "number") -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PortfolioError(f"{field} must be a decimal number") from exc
    if (
        not number.is_finite()
        or number.copy_abs() > Decimal(10**15)
        or (number != ZERO and number.adjusted() < -18)
    ):
        raise PortfolioError(f"{field} must be finite and within the accounting range")
    return number


def _positive(value: Any, field: str) -> Decimal:
    number = _decimal(value, field)
    if number <= ZERO:
        raise PortfolioError(f"{field} must be positive")
    return number


def _nonnegative(value: Any, field: str) -> Decimal:
    number = _decimal(value, field)
    if number < ZERO:
        raise PortfolioError(f"{field} cannot be negative")
    return number


def _time(value: datetime | str) -> datetime:
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
        raise PortfolioError("Portfolio timestamps require an explicit timezone")
    return stamp.astimezone(UTC)


def _stamp(value: datetime | str) -> str:
    return _time(value).isoformat(timespec="microseconds")


def _number(value: Decimal) -> str:
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _encode(value: Any) -> str:
    if isinstance(value, Decimal):
        return _number(value)
    if isinstance(value, datetime):
        return _stamp(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"Unsupported journal value: {type(value).__name__}")


def _json(value: Any) -> str:
    return json.dumps(value, default=_encode, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _sign(value: Decimal) -> int:
    return (value > ZERO) - (value < ZERO)


def _symbol(value: str) -> str:
    value = value.upper()
    if not _SYMBOL.fullmatch(value):
        raise PortfolioError(f"Invalid instrument symbol: {value}")
    return value


def _leverage(value: Any) -> Decimal:
    value = _positive(value, "leverage")
    if not ONE <= value <= 50:
        raise PortfolioError("Simulated leverage must be between 1 and 50")
    return value


def _request(value: OrderRequest) -> OrderRequest:
    quantity = _decimal(value.quantity, "quantity")
    if not value.order_id or not value.account_id or quantity == ZERO:
        raise PortfolioError("Order ID, account ID, and a nonzero signed quantity are required")
    if value.order_type not in {"market", "limit", "stop", "stop_limit"}:
        raise PortfolioError(f"Unsupported order type: {value.order_type}")
    if value.time_in_force not in {"day", "gtc", "ioc", "fok"}:
        raise PortfolioError(f"Unsupported time in force: {value.time_in_force}")
    if value.extended_hours and (value.order_type != "limit" or value.time_in_force not in {"day", "gtc"}):
        raise PortfolioError("Extended-hours orders require a DAY or GTC limit")
    if (value.limit_price is None) != (value.order_type not in {"limit", "stop_limit"}):
        raise PortfolioError("Limit price must match the order type")
    if (value.stop_price is None) != (value.order_type not in {"stop", "stop_limit"}):
        raise PortfolioError("Stop price must match the order type")
    time = _time(value.submitted_at)
    expires = _time(value.expires_at) if value.expires_at is not None else None
    if expires is not None and expires <= time:
        raise PortfolioError("Order expiry must follow submission")
    hold_until = _time(value.hold_until) if value.hold_until is not None else None
    if hold_until is not None and hold_until <= time:
        raise PortfolioError("Position hold deadline must follow submission")
    stop_loss = (
        _nonnegative(value.stop_loss_pct, "stop loss percent") if value.stop_loss_pct is not None else None
    )
    if stop_loss is not None and stop_loss > 100:
        raise PortfolioError("Stop loss percent cannot exceed 100")
    return replace(
        value,
        symbol=_symbol(value.symbol),
        quantity=quantity,
        submitted_at=time,
        expires_at=expires,
        hold_until=hold_until,
        price_hint=_positive(value.price_hint, "price hint"),
        multiplier=_positive(value.multiplier, "instrument multiplier"),
        leverage=_leverage(value.leverage),
        limit_price=_positive(value.limit_price, "limit price") if value.limit_price is not None else None,
        stop_price=_positive(value.stop_price, "stop price") if value.stop_price is not None else None,
        stop_loss_pct=stop_loss or None,
    )


def _order_row(row: sqlite3.Row) -> Order:
    request = json.loads(row["request"])
    for field in (
        "quantity",
        "price_hint",
        "limit_price",
        "stop_price",
        "multiplier",
        "leverage",
        "stop_loss_pct",
    ):
        if request.get(field) is not None:
            request[field] = Decimal(request[field])
    for field in ("submitted_at", "expires_at", "hold_until"):
        if request.get(field) is not None:
            request[field] = _time(request[field])
    return Order(
        **request,
        status=row["status"],
        filled_quantity=Decimal(row["filled_quantity"]),
        filled_notional=Decimal(row["filled_notional"]),
        reserved_usd=Decimal(row["reserved_usd"]),
        broker_order_id=row["broker_order_id"],
        broker_status=row["broker_status"],
        broker_intent=row["broker_intent"],
        status_reason=row["status_reason"],
        updated_at=_time(row["updated_at"]),
        triggered_at=_time(row["triggered_at"]) if row["triggered_at"] else None,
    )


def _fill_row(row: sqlite3.Row) -> Fill:
    values = {key: row[key] for key in Fill.__dataclass_fields__}
    for field in (
        "quantity",
        "price",
        "commission",
        "slippage_usd",
        "realized_pnl_usd",
        "closed_quantity",
        "multiplier",
    ):
        values[field] = Decimal(values[field])
    values["at"] = _time(values["at"])
    values["received_at"] = _time(values["received_at"]) if values["received_at"] else None
    return Fill(**values)


def _lot_row(row: sqlite3.Row) -> Lot:
    values = dict(row)
    for field in ("quantity", "cost", "multiplier"):
        values[field] = Decimal(values[field])
    values["opened_at"] = _time(values["opened_at"])
    return Lot(**values)


def _mark_row(data: str) -> NetWorth:
    values = json.loads(data)
    values.setdefault("forward_funding_usd", "0")
    values.setdefault("fx_source_url", None)
    for key, value in values.items():
        if key.endswith(("_usd", "_cny")) or key in {"fx_cny_per_usd", "drawdown"}:
            values[key] = Decimal(value)
    values["at"] = _time(values["at"])
    values["fx_observed_at"] = _time(values["fx_observed_at"])
    values["missing_symbols"] = tuple(values["missing_symbols"])
    return NetWorth(**values)


def _split_lots(lots: list[Lot], symbol: str, ratio: Decimal, step: Decimal | None) -> tuple[list[Lot], Decimal, Decimal]:
    adjusted = [replace(lot, quantity=lot.quantity * ratio, cost=lot.cost / ratio)
                if lot.symbol == symbol and lot.instrument_type not in _SPLIT_EXEMPT else lot for lot in lots]
    if step is None:
        return adjusted, ZERO, ZERO
    indexes = [index for index, lot in enumerate(adjusted)
               if lot.symbol == symbol and lot.instrument_type not in _SPLIT_EXEMPT]
    quantity = sum((adjusted[index].quantity for index in indexes), ZERO)
    rounded = quantity.quantize(step, rounding=ROUND_DOWN)
    closest = quantity.quantize(step)
    if indexes and abs(quantity - closest) <= Decimal("1e-21"):
        last = indexes[-1]
        adjusted[last] = replace(adjusted[last], quantity=adjusted[last].quantity + (closest - quantity))
        return [lot for lot in adjusted if lot.quantity], ZERO, ZERO
    remainder = quantity - rounded
    unallocated, basis = abs(remainder), ZERO
    for index in reversed(indexes):
        if not unallocated:
            break
        lot = adjusted[index]
        remove = min(unallocated, abs(lot.quantity)) * _sign(lot.quantity)
        adjusted[index] = replace(lot, quantity=lot.quantity - remove)
        unallocated -= abs(remove)
        basis += remove * lot.cost * lot.multiplier
    return [lot for lot in adjusted if lot.quantity], remainder, basis


def _trade(
    lots: list[Lot], order: Order, qty: Decimal, price: Decimal, at: datetime, fill_id: str
) -> tuple[list[Lot], Decimal, Decimal]:
    """Close opposite lots FIFO, then open any unmatched signed units."""
    updated = []
    remaining = qty
    realized = closed_quantity = ZERO
    for lot in lots:
        if lot.symbol != order.symbol or _sign(lot.quantity) * _sign(remaining) >= 0:
            updated.append(lot)
            continue
        consumed = min(abs(remaining), abs(lot.quantity))
        closed_quantity += consumed
        realized += consumed * (price - lot.cost) * lot.multiplier * _sign(lot.quantity)
        lot_remainder = lot.quantity + consumed * _sign(remaining)
        remaining += consumed * _sign(lot.quantity)
        if lot_remainder:
            updated.append(replace(lot, quantity=lot_remainder))
    if remaining:
        updated.append(
            Lot(
                fill_id,
                order.account_id,
                order.symbol,
                remaining,
                price,
                at,
                order.instrument_type,
                order.multiplier,
                order.sector,
            )
        )
    return updated, realized, closed_quantity


def _market_values(
    lots: list[Lot], prices: Mapping[str, Decimal]
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Return equity contribution, gross/net notionals, unrealized P/L and short proceeds."""
    equity = gross = net = unrealized = short_proceeds = ZERO
    for lot in lots:
        price = prices.get(lot.symbol, lot.cost)
        value = lot.quantity * price * lot.multiplier
        pnl = lot.quantity * (price - lot.cost) * lot.multiplier
        derivative = lot.instrument_type in _DERIVATIVES
        equity += pnl if derivative else value
        gross += abs(value)
        net += value
        unrealized += pnl
        if not derivative and lot.quantity < ZERO:
            short_proceeds += abs(lot.quantity) * lot.cost * lot.multiplier
    return equity, gross, net, unrealized, short_proceeds


def _prices(prices: Mapping[str, Any] | None) -> dict[str, Decimal]:
    return {_symbol(symbol): _positive(price, "mark price") for symbol, price in (prices or {}).items()}


class PortfolioLedger:
    def __init__(self, path: str | Path = ":memory:", *, base_capital_cny: Decimal = STARTING_CAPITAL_CNY):
        self.path = str(path)
        self.base_capital_cny = _positive(base_capital_cny, "initial capital")
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=15)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = FULL")
        try:
            self._migrate()
        except BaseException:
            self._db.close()
            raise

    @contextmanager
    def _write(self) -> Iterator[None]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def _migrate(self) -> None:
        with self._write():
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= _SCHEMA_VERSION:
                raise PortfolioError(f"Unsupported portfolio schema version: {version}")
            if version == 0:
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        self._db.execute(statement)
            if version < 2:
                self._db.execute("ALTER TABLE orders ADD COLUMN broker_intent TEXT")
            if version < 3:
                self._db.execute(
                    "CREATE TABLE risk_trails (account_id TEXT NOT NULL REFERENCES accounts, lot_id TEXT NOT NULL, "
                    "favorable_ratio TEXT NOT NULL, PRIMARY KEY (account_id,lot_id))"
                )
            if version < 4:
                self._db.execute("ALTER TABLE accounts ADD COLUMN cash_cny TEXT NOT NULL DEFAULT '0'")
                self._db.execute("ALTER TABLE journal ADD COLUMN cash_delta_cny TEXT NOT NULL DEFAULT '0'")
            if version < 5:
                self._db.execute("ALTER TABLE fills ADD COLUMN closed_quantity TEXT NOT NULL DEFAULT '0'")
                self._db.execute("ALTER TABLE fills ADD COLUMN multiplier TEXT NOT NULL DEFAULT '1'")
                self._db.execute("ALTER TABLE fills ADD COLUMN received_at TEXT")
                for row in self._db.execute("SELECT DISTINCT account_id FROM fills").fetchall():
                    self._replay_lots(row[0], correct_realized=True)
            if version < 6:
                self._db.execute(
                    "CREATE TABLE IF NOT EXISTS performance_days ("
                    "account_id TEXT NOT NULL REFERENCES accounts, day TEXT NOT NULL, data TEXT NOT NULL, "
                    "PRIMARY KEY(account_id,day))"
                )
                self._rebuild_performance()
            if version < 7:
                self._db.execute(
                    "CREATE TABLE IF NOT EXISTS risk_high_water (account_id TEXT PRIMARY KEY REFERENCES accounts, "
                    "equity_cny TEXT NOT NULL, at TEXT NOT NULL)"
                )
            if version < _SCHEMA_VERSION:
                self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @property
    def archive_revision(self) -> int:
        with self._lock:
            return self._db.total_changes

    def backup(self, path: str | Path) -> Path:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb"):
            pass
        try:
            with self._lock, closing(sqlite3.connect(destination)) as db:
                self._db.backup(db)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        return destination

    def _account_row(self, account_id: str) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
        if row is None:
            raise KeyError(account_id)
        return row

    def _journal(
        self,
        account_id: str,
        entry_id: str,
        at: datetime,
        category: str,
        cash_delta: Decimal = ZERO,
        symbol: str | None = None,
        details: dict | None = None,
        *,
        cash_delta_cny: Decimal = ZERO,
    ) -> None:
        self._db.execute(
            "INSERT INTO journal(account_id,entry_id,at,category,symbol,cash_delta_usd,details,cash_delta_cny) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                account_id,
                entry_id,
                _stamp(at),
                category,
                symbol,
                _number(cash_delta),
                _json(details or {}),
                _number(cash_delta_cny),
            ),
        )
        if cash_delta or cash_delta_cny:
            account = self._account_row(account_id)
            usd = Decimal(account["cash_usd"]) + cash_delta
            cny = Decimal(account["cash_cny"]) + cash_delta_cny
            self._db.execute(
                "UPDATE accounts SET cash_usd=?,cash_cny=? WHERE account_id=?",
                (_number(usd), _number(cny), account_id),
            )

    def _entry(self, account_id: str, entry_id: str) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT * FROM journal WHERE account_id = ? AND entry_id = ?",
            (account_id, entry_id),
        ).fetchone()

    def _balance_fields(self, account_id: str, at: datetime | None = None) -> dict[str, Decimal]:
        where = "account_id = ?"
        params = [account_id]
        if at is not None:
            where += " AND at <= ?"
            params.append(_stamp(at))
        result = {
            "cash_usd": ZERO,
            "cash_cny": ZERO,
            "net_converted_usd": ZERO,
            "conversion_fees_usd": ZERO,
            "conversion_fees_cny": ZERO,
            "realized_pnl_usd": ZERO,
            "slippage_usd": ZERO,
            "commissions_usd": ZERO,
            "margin_interest_usd": ZERO,
            "borrow_fees_usd": ZERO,
            "forward_funding_usd": ZERO,
            "dividends_usd": ZERO,
        }
        rows = self._db.execute(
            f"SELECT category,cash_delta_usd,cash_delta_cny,details FROM journal WHERE {where}", params
        )
        for row in rows:
            result["cash_usd"] += Decimal(row["cash_delta_usd"])
            result["cash_cny"] += Decimal(row["cash_delta_cny"])
            if row["category"] not in {"fill", "financing", "dividend", "charge", "currency_conversion", "split_cash_in_lieu"}:
                continue
            details = json.loads(row["details"])
            if row["category"] == "dividend":
                result["dividends_usd"] += Decimal(row["cash_delta_usd"])
            for key in result.keys() - {"cash_usd", "cash_cny", "dividends_usd"}:
                result[key] += Decimal(details.get(key, "0"))
        return result

    def _reserved(self, account_id: str, exclude_order_id: str | None = None) -> Decimal:
        return sum(
            (
                Decimal(row["reserved_usd"])
                for row in self._db.execute(
                    "SELECT order_id,reserved_usd FROM orders WHERE account_id = ? AND status IN ('pending','partially_filled')",
                    (account_id,),
                )
                if row["order_id"] != exclude_order_id
            ),
            ZERO,
        )

    def _account(self, row: sqlite3.Row) -> Account:
        account_id = row["account_id"]
        return Account(
            account_id=account_id,
            kind=row["kind"],
            opened_at=_time(row["opened_at"]),
            initial_cny=Decimal(row["initial_cny"]),
            initial_usd=Decimal(row["initial_usd"]),
            initial_fx_cny_per_usd=Decimal(row["initial_fx_cny_per_usd"]),
            initial_fx_source=row["initial_fx_source"],
            initial_fx_observed_at=_time(row["initial_fx_observed_at"]),
            reserved_usd=self._reserved(account_id),
            **self._balance_fields(account_id),
        )

    def open_account(
        self,
        account_id: str,
        fx_cny_per_usd: Decimal,
        at: datetime,
        *,
        kind: str = "strategy",
        source_url: str | None = None,
        fx_observed_at: datetime | None = None,
    ) -> Account:
        at = _time(at)
        fx_at = _time(fx_observed_at or at)
        rate = _positive(fx_cny_per_usd, "opening USD/CNY rate")
        if not account_id or not kind or fx_at > at:
            raise PortfolioError("Account and timely opening FX provenance are required")
        with self._write():
            old = self._db.execute("SELECT * FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
            if old is not None:
                if old["kind"] != kind:
                    raise PortfolioError("An existing account cannot change its role")
                return self._account(old)
            initial_usd = self.base_capital_cny / rate
            self._db.execute(
                "INSERT INTO accounts(account_id,kind,opened_at,initial_cny,initial_usd,initial_fx_cny_per_usd,"
                "initial_fx_source,initial_fx_observed_at,cash_usd) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    account_id,
                    kind,
                    _stamp(at),
                    _number(self.base_capital_cny),
                    _number(initial_usd),
                    _number(rate),
                    source_url,
                    _stamp(fx_at),
                    "0",
                ),
            )
            self._journal(
                account_id,
                "opening",
                at,
                "account_opened",
                initial_usd,
                details={
                    "initial_cny": self.base_capital_cny,
                    "rate": rate,
                    "source_url": source_url,
                    "fx_observed_at": fx_at,
                },
            )
            return self._account(self._account_row(account_id))

    def account(self, account_id: str) -> Account:
        with self._lock:
            return self._account(self._account_row(account_id))

    def accounts(self) -> list[Account]:
        with self._lock:
            return [
                self._account(row) for row in self._db.execute("SELECT * FROM accounts ORDER BY account_id")
            ]

    def list_open_accounts(self) -> list[Account]:
        return self.accounts()

    def _lots(self, account_id: str, symbol: str | None = None) -> list[Lot]:
        sql = "SELECT * FROM lots WHERE account_id = ?"
        params = [account_id]
        if symbol is not None:
            sql += " AND symbol = ?"
            params.append(symbol)
        return [_lot_row(row) for row in self._db.execute(sql + " ORDER BY opened_at, rowid", params)]

    def lots(self, account_id: str, symbol: str | None = None) -> list[Lot]:
        with self._lock:
            self._account_row(account_id)
            return self._lots(account_id, _symbol(symbol) if symbol is not None else None)

    def positions(self, account_id: str) -> list[Position]:
        with self._lock:
            self._account_row(account_id)
            groups: dict[str, list[Lot]] = {}
            for lot in self._lots(account_id):
                groups.setdefault(lot.symbol, []).append(lot)
            if not groups:
                return []
            realized: dict[str, Decimal] = {}
            for row in self._db.execute(
                "SELECT symbol,realized_pnl_usd FROM fills WHERE account_id = ?", (account_id,)
            ):
                realized[row["symbol"]] = realized.get(row["symbol"], ZERO) + Decimal(row["realized_pnl_usd"])
            results = []
            for symbol, lots in sorted(groups.items()):
                first = lots[0]
                qty = sum((lot.quantity for lot in lots), ZERO)
                avg = sum((lot.quantity * lot.cost for lot in lots), ZERO) / qty
                results.append(
                    Position(
                        account_id,
                        symbol,
                        qty,
                        avg,
                        realized.get(symbol, ZERO),
                        first.multiplier,
                        first.instrument_type,
                        first.sector,
                    )
                )
            return results

    def _store_lots(self, account_id: str, symbol: str, lots: list[Lot]) -> None:
        self._db.execute("DELETE FROM lots WHERE account_id = ? AND symbol = ?", (account_id, symbol))
        self._db.executemany(
            "INSERT INTO lots VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (
                    lot.account_id,
                    lot.symbol,
                    lot.lot_id,
                    _stamp(lot.opened_at),
                    _number(lot.quantity),
                    _number(lot.cost),
                    lot.instrument_type,
                    _number(lot.multiplier),
                    lot.sector,
                )
                for lot in lots
                if lot.symbol == symbol
            ],
        )

    def _later_economic_event(self, account_id: str, at: datetime, symbol: str | None = None) -> bool:
        sql = "SELECT 1 FROM journal WHERE account_id=? AND at>? AND category IN ('fill','split')"
        params = [account_id, _stamp(at)]
        if symbol is not None:
            sql += " AND symbol=?"
            params.append(symbol)
        return self._db.execute(sql + " LIMIT 1", params).fetchone() is not None

    def _lots_at(self, account_id: str, at: datetime) -> list[Lot]:
        if not self._later_economic_event(account_id, at):
            return self._lots(account_id)
        return self._replay_lots(account_id, to=at)

    def _replay_lots(
        self,
        account_id: str,
        *,
        to: datetime | None = None,
        symbol: str | None = None,
        correct_realized: bool = False,
    ) -> list[Lot]:
        lots: list[Lot] = []
        sql = "SELECT * FROM journal WHERE account_id=? AND category IN ('fill','split')"
        params = [account_id]
        if to is not None:
            sql += " AND at<=?"
            params.append(_stamp(to))
        if symbol is not None:
            sql += " AND symbol=?"
            params.append(symbol)
        rows = self._db.execute(sql + " ORDER BY at,seq", params).fetchall()
        cash_correction = ZERO
        for row in rows:
            details = json.loads(row["details"])
            if row["category"] == "split":
                step = Decimal(details["quantity_step"]) if "quantity_step" in details else None
                lots, _, _ = _split_lots(lots, row["symbol"], Decimal(details["ratio"]), step)
            else:
                order = self._order(details["order_id"])
                lots, realized, closed_quantity = _trade(
                    lots,
                    order,
                    Decimal(details["quantity"]),
                    Decimal(details["price"]),
                    _time(row["at"]),
                    details["fill_id"],
                )
                prior = Decimal(details["realized_pnl_usd"])
                if correct_realized and (
                    realized != prior
                    or closed_quantity != Decimal(details.get("closed_quantity", "-1"))
                    or order.multiplier != Decimal(details.get("multiplier", "-1"))
                ):
                    delta = realized - prior if order.instrument_type in _DERIVATIVES else ZERO
                    cash_correction += delta
                    details["realized_pnl_usd"] = realized
                    details["closed_quantity"] = closed_quantity
                    details["multiplier"] = order.multiplier
                    self._db.execute(
                        "UPDATE fills SET realized_pnl_usd=?,closed_quantity=?,multiplier=? WHERE account_id=? AND fill_id=?",
                        (
                            _number(realized),
                            _number(closed_quantity),
                            _number(order.multiplier),
                            account_id,
                            details["fill_id"],
                        ),
                    )
                    self._db.execute(
                        "UPDATE journal SET cash_delta_usd=?,details=? WHERE seq=?",
                        (_number(Decimal(row["cash_delta_usd"]) + delta), _json(details), row["seq"]),
                    )
        if cash_correction:
            cash = Decimal(self._account_row(account_id)["cash_usd"]) + cash_correction
            self._db.execute("UPDATE accounts SET cash_usd=? WHERE account_id=?", (_number(cash), account_id))
        return lots

    def _order(self, order_id: str) -> Order:
        row = self._db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if row is None:
            raise KeyError(order_id)
        return _order_row(row)

    def order(self, order_id: str) -> Order:
        with self._lock:
            return self._order(order_id)

    def orders(self, account_id: str, statuses: tuple[str, ...] | set[str] | None = None) -> list[Order]:
        with self._lock:
            self._account_row(account_id)
            params = [account_id]
            sql = "SELECT * FROM orders WHERE account_id = ?"
            if statuses is not None:
                if not statuses:
                    return []
                sql += " AND status IN (" + ",".join("?" * len(statuses)) + ")"
                params.extend(statuses)
            return [
                _order_row(row) for row in self._db.execute(sql + " ORDER BY submitted_at, rowid", params)
            ]

    def _mark_price_row(self, account_id: str, at: datetime) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT * FROM marks WHERE account_id = ? AND at <= ? ORDER BY at DESC,rowid DESC LIMIT 1",
            (account_id, _stamp(at)),
        ).fetchone()

    def _known_prices(self, account_id: str, at: datetime) -> dict[str, Decimal]:
        row = self._mark_price_row(account_id, at)
        return {symbol: Decimal(price) for symbol, price in json.loads(row["prices"]).items()} if row else {}

    @staticmethod
    def _opening_units(quantity: Decimal, inventory: Decimal, other_closing: Decimal = ZERO) -> Decimal:
        if _sign(quantity) * _sign(inventory) >= 0:
            return abs(quantity)
        closing = max(ZERO, abs(inventory) - other_closing)
        return max(ZERO, abs(quantity) - closing)

    def _remaining_reserve(
        self, order: OrderRequest, remaining: Decimal, lots: list[Lot], exclude: str | None = None
    ) -> Decimal:
        inventory = sum((lot.quantity for lot in lots if lot.symbol == order.symbol), ZERO)
        pending_closes = sum(
            (
                abs(other.remaining)
                for other in self.orders(order.account_id, ACTIVE_STATUSES)
                if other.order_id != exclude
                and other.symbol == order.symbol
                and _sign(other.remaining) * _sign(inventory) < 0
            ),
            ZERO,
        )
        opened = self._opening_units(remaining, inventory, pending_closes)
        if order.reduce_only and opened:
            raise PortfolioError("Reduce-only order exceeds unreserved opposite inventory")
        price = max(order.price_hint, order.limit_price or ZERO, order.stop_price or ZERO)
        return opened * price * order.multiplier / order.leverage

    def reserve_order(
        self,
        request: OrderRequest,
        *,
        prices: Mapping[str, Decimal] | None = None,
        reservation_per_unit: Decimal | None = None,
    ) -> Order:
        request = _request(request)
        encoded = _json(asdict(request))
        with self._write():
            account = self._account_row(request.account_id)
            old = self._db.execute(
                "SELECT request FROM orders WHERE order_id = ?", (request.order_id,)
            ).fetchone()
            if old is not None:
                if old["request"] != encoded:
                    raise PortfolioError("The order ID is already bound to another request")
                return self._order(request.order_id)
            if request.submitted_at < _time(account["opened_at"]):
                raise PortfolioError("Order submission precedes account opening")
            lots = self._lots(request.account_id)
            same_symbol = [lot for lot in lots if lot.symbol == request.symbol]
            pending = [
                other
                for other in self.orders(request.account_id, ACTIVE_STATUSES)
                if other.symbol == request.symbol
            ]
            if any(
                obj.multiplier != request.multiplier or obj.instrument_type != request.instrument_type
                for obj in (*same_symbol, *pending)
            ):
                raise PortfolioError("Instrument multiplier and kind must match existing activity")
            reserved = self._remaining_reserve(request, request.quantity, lots)
            if reserved and reservation_per_unit is not None:
                minimum = _nonnegative(reservation_per_unit, "reservation per unit")
                reserved = max(reserved, minimum * abs(request.quantity))
            known = {**self._known_prices(request.account_id, request.submitted_at), **_prices(prices)}
            known.setdefault(request.symbol, request.price_hint)
            equity_value, gross, _, _, _ = _market_values(lots, known)
            equity = Decimal(account["cash_usd"]) + equity_value
            free = equity - gross / request.leverage - self._reserved(request.account_id)
            if reserved > max(ZERO, free):
                raise InsufficientBuyingPower("Order exceeds the available initial margin")
            try:
                self._db.execute(
                    "INSERT INTO orders(order_id,account_id,symbol,submitted_at,request,status,reserved_usd,"
                    "updated_at,external_client_id) VALUES (?,?,?,?,?,'pending',?,?,?)",
                    (
                        request.order_id,
                        request.account_id,
                        request.symbol,
                        _stamp(request.submitted_at),
                        encoded,
                        _number(reserved),
                        _stamp(request.submitted_at),
                        request.external_client_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise PortfolioError("External client order ID is already in use") from exc
            self._journal(
                request.account_id,
                f"order:{request.order_id}",
                request.submitted_at,
                "order_reserved",
                symbol=request.symbol,
                details={"order_id": request.order_id, "reserved_usd": reserved},
            )
            return self._order(request.order_id)

    def apply_fill(
        self,
        order_id: str,
        fill_id: str,
        qty: Decimal,
        price: Decimal,
        at: datetime,
        commission: Decimal = ZERO,
        *,
        reference_price: Decimal | None = None,
        allow_over_margin: bool = False,
        allow_late: bool = False,
        received_at: datetime | None = None,
        execution_witness: dict | None = None,
    ) -> Fill:
        qty = _decimal(qty, "fill quantity")
        price = _positive(price, "fill price")
        commission = _nonnegative(commission, "commission")
        reference = _positive(reference_price, "reference price") if reference_price is not None else price
        at = _time(at)
        observed = _time(received_at) if received_at is not None else (None if allow_late else at)
        if observed is not None and observed < at:
            raise PortfolioError("Fill observation precedes its execution timestamp")
        if not fill_id or qty == ZERO:
            raise PortfolioError("Fill ID and signed quantity are required")
        with self._write():
            order = self._order(order_id)
            account_id, symbol = order.account_id, order.symbol
            previous = self._db.execute(
                "SELECT * FROM fills WHERE account_id = ? AND fill_id = ?",
                (account_id, fill_id),
            ).fetchone()
            if previous is not None:
                fill = _fill_row(previous)
                if (fill.order_id, fill.quantity, fill.price, fill.commission) != (
                    order_id,
                    qty,
                    price,
                    commission,
                ):
                    raise PortfolioError("The fill ID is already bound to a different execution")
                return fill
            if order.status not in ACTIVE_STATUSES and not (
                allow_late and order.status == "canceled" and order.broker_order_id
            ):
                raise PortfolioError(f"Cannot fill an order in {order.status} status")
            if _sign(qty) != _sign(order.quantity) or abs(qty) > abs(order.remaining):
                raise PortfolioError("Fill exceeds or opposes the order's remaining quantity")
            if at < order.submitted_at or (order.expires_at and at > order.expires_at and not allow_late):
                raise PortfolioError("Fill timestamp is outside the order's active interval")
            if order.limit_price is not None and (price - order.limit_price) * qty > ZERO:
                raise PortfolioError("Fill price is worse than the order limit")
            if order.order_type in {"stop", "stop_limit"} and order.triggered_at is None and not allow_late:
                raise PortfolioError("Stop order has not been triggered")
            if order.triggered_at is not None and at < order.triggered_at:
                raise PortfolioError("Fill precedes the order's stop trigger")
            retrospective = self._later_economic_event(account_id, at, symbol)
            if retrospective and not allow_late:
                raise PortfolioError("Out-of-order execution requires broker reconciliation")
            symbol_lots = (
                self._replay_lots(account_id, to=at, symbol=symbol)
                if retrospective
                else self._lots(account_id, symbol)
            )
            inventory = sum((lot.quantity for lot in symbol_lots), ZERO)
            if order.reduce_only and self._opening_units(qty, inventory):
                raise PortfolioError("Reduce-only fill would increase exposure")
            updated_lots, realized, closed_quantity = _trade(symbol_lots, order, qty, price, at, fill_id)
            rest = order.remaining - qty
            status = (
                "filled" if not rest else "canceled" if order.status == "canceled" else "partially_filled"
            )
            notional = abs(qty) * price * order.multiplier
            cash_delta = (
                realized if order.instrument_type in _DERIVATIVES else -qty * price * order.multiplier
            )
            cash_delta -= commission
            slippage = (price - reference) * qty * order.multiplier
            account = self._account_row(account_id)
            all_lots = [lot for lot in self._lots(account_id) if lot.symbol != symbol]
            known = {**self._known_prices(account_id, at), symbol: price}
            equity_value, gross, _, _, _ = _market_values(all_lots + updated_lots, known)
            _, previous_gross, _, _, _ = _market_values(all_lots + symbol_lots, known)
            reserved = (
                self._remaining_reserve(order, rest, updated_lots, order_id)
                if status in ACTIVE_STATUSES
                else ZERO
            )
            if reserved and order.reserved_usd and order.remaining:
                reserved = max(reserved, order.reserved_usd * abs(rest / order.remaining))
            free = Decimal(account["cash_usd"]) + cash_delta + equity_value
            required = gross / order.leverage + reserved + self._reserved(account_id, order_id)
            if not allow_over_margin and gross > previous_gross and free < required:
                raise InsufficientBuyingPower("Execution price would exceed available initial margin")
            if not retrospective:
                self._store_lots(account_id, symbol, updated_lots)
            self._db.execute(
                "INSERT INTO fills(account_id,fill_id,order_id,symbol,quantity,price,at,commission,slippage_usd,"
                "realized_pnl_usd,closed_quantity,multiplier,received_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    account_id,
                    fill_id,
                    order_id,
                    symbol,
                    _number(qty),
                    _number(price),
                    _stamp(at),
                    _number(commission),
                    _number(slippage),
                    _number(realized),
                    _number(closed_quantity),
                    _number(order.multiplier),
                    _stamp(observed) if observed is not None else None,
                ),
            )
            self._db.execute(
                "UPDATE orders SET status=?, filled_quantity=?, filled_notional=?, reserved_usd=?, updated_at=? "
                "WHERE order_id=?",
                (
                    status,
                    _number(order.filled_quantity + qty),
                    _number(order.filled_notional + notional),
                    _number(reserved),
                    max(_stamp(order.updated_at or at), _stamp(observed or at)),
                    order_id,
                ),
            )
            self._journal(
                account_id,
                f"fill:{fill_id}",
                at,
                "fill",
                cash_delta,
                symbol,
                {
                    "order_id": order_id,
                    "fill_id": fill_id,
                    "quantity": qty,
                    "price": price,
                    "reference_price": reference,
                    "realized_pnl_usd": realized,
                    "closed_quantity": closed_quantity,
                    "multiplier": order.multiplier,
                    "received_at": observed,
                    "commissions_usd": commission,
                    "slippage_usd": slippage,
                    **({"execution_witness": execution_witness} if execution_witness is not None else {}),
                },
            )
            if retrospective:
                corrected = self._replay_lots(account_id, symbol=symbol, correct_realized=True)
                self._store_lots(account_id, symbol, corrected)
            return Fill(
                fill_id,
                order_id,
                account_id,
                symbol,
                qty,
                price,
                at,
                commission,
                slippage,
                realized,
                closed_quantity,
                order.multiplier,
                observed,
            )

    def fills(
        self,
        account_id: str,
        *,
        order_id: str | None = None,
        limit: int | None = None,
    ) -> list[Fill]:
        with self._lock:
            self._account_row(account_id)
            params: list[Any] = [account_id]
            sql = "SELECT * FROM fills WHERE account_id = ?"
            if order_id is not None:
                sql += " AND order_id = ?"
                params.append(order_id)
            if limit is not None:
                sql = f"SELECT * FROM ({sql} ORDER BY at DESC,seq DESC LIMIT ?) ORDER BY at,seq"
                params.append(max(0, limit))
            else:
                sql += " ORDER BY at,seq"
            return [_fill_row(row) for row in self._db.execute(sql, params)]

    def used_fill_quantity(self, account_id: str, prefix: str) -> Decimal:
        with self._lock:
            return sum(
                (
                    abs(Decimal(row[0]))
                    for row in self._db.execute(
                        "SELECT quantity FROM fills WHERE account_id=? AND substr(fill_id,1,?)=?",
                        (account_id, len(prefix), prefix),
                    )
                ),
                ZERO,
            )

    def fill_by_id(self, account_id: str, fill_id: str) -> Fill | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM fills WHERE account_id=? AND fill_id=?",
                (account_id, fill_id),
            ).fetchone()
            return _fill_row(row) if row else None

    def _finish(self, order: Order, at: datetime, reason: str, status: str) -> Order:
        if order.status in TERMINAL_STATUSES:
            return order
        if at < order.submitted_at:
            raise PortfolioError("Order update precedes submission")
        self._db.execute(
            "UPDATE orders SET status=?, reserved_usd='0', status_reason=?, updated_at=? WHERE order_id=?",
            (status, reason, max(_stamp(order.updated_at or at), _stamp(at)), order.order_id),
        )
        self._journal(
            order.account_id,
            f"order:{order.order_id}:terminal",
            at,
            f"order_{status}",
            symbol=order.symbol,
            details={"order_id": order.order_id, "reason": reason},
        )
        return self._order(order.order_id)

    def cancel_order(self, order_id: str, at: datetime, reason: str = "", status: str = "canceled") -> Order:
        if status not in {"canceled", "expired", "rejected"}:
            raise PortfolioError("Cancellation requires a canceled, expired, or rejected status")
        with self._write():
            return self._finish(self._order(order_id), _time(at), reason, status)

    def update_order_broker(
        self,
        order_id: str,
        broker_order_id: str,
        remote_status: str,
        at: datetime,
        detail: str | None = None,
    ) -> Order:
        at = _time(at)
        if not broker_order_id or not remote_status:
            raise PortfolioError("External order ID and status are required")
        with self._write():
            order = self._order(order_id)
            if order.broker_order_id and order.broker_order_id != broker_order_id:
                raise PortfolioError("An order cannot be rebound to another external ID")
            if at < order.submitted_at:
                raise PortfolioError("External update precedes order submission")
            if order.broker_order_id == broker_order_id and order.broker_status == remote_status:
                return order
            remote_terminal = {"filled", "canceled", "cancelled", "expired", "rejected", "replaced"}
            if order.broker_status in remote_terminal and remote_status not in remote_terminal:
                return order
            self._db.execute(
                "UPDATE orders SET broker_order_id=?,broker_status=?,updated_at=?,broker_intent=? WHERE order_id=?",
                (
                    broker_order_id,
                    remote_status,
                    max(_stamp(order.updated_at or at), _stamp(at)),
                    "cancel_requested" if order.cancel_requested else None,
                    order_id,
                ),
            )
            self._journal(
                order.account_id,
                f"order:{order_id}:broker:{remote_status}:{_stamp(at)}",
                at,
                "broker_update",
                symbol=order.symbol,
                details={
                    "order_id": order_id,
                    "broker_order_id": broker_order_id,
                    "status": remote_status,
                    "detail": detail,
                },
            )
            return self._order(order_id)

    def set_order_remote_intent(self, order_id: str, status: str, at: datetime) -> Order:
        if status not in {"submit_intent", "submit_unknown", "cancel_requested"}:
            raise PortfolioError("Unsupported external order intent")
        at = _time(at)
        with self._write():
            order = self._order(order_id)
            if at < order.submitted_at:
                raise PortfolioError("External intent precedes order submission")
            if not order.external_client_id:
                raise PortfolioError("External intent requires a durable client order ID")
            if order.status in TERMINAL_STATUSES or order.cancel_requested or order.broker_intent == status:
                return order
            if order.broker_order_id and status != "cancel_requested":
                return order
            self._db.execute(
                "UPDATE orders SET broker_intent=?,updated_at=? WHERE order_id=?",
                (status, max(_stamp(order.updated_at or at), _stamp(at)), order_id),
            )
            self._journal(
                order.account_id,
                f"order:{order_id}:intent:{status}:{_stamp(at)}",
                at,
                "broker_intent",
                symbol=order.symbol,
                details={"order_id": order_id, "intent": status},
            )
            return self._order(order_id)

    def update_order_trigger(self, order_id: str, at: datetime) -> Order:
        at = _time(at)
        with self._write():
            order = self._order(order_id)
            if order.triggered_at is not None:
                return order
            if order.order_type not in {"stop", "stop_limit"} or order.status not in ACTIVE_STATUSES:
                raise PortfolioError("Only an active stop order can trigger")
            if at < order.submitted_at or (order.expires_at and at > order.expires_at):
                raise PortfolioError("Stop trigger is outside the order's active interval")
            self._db.execute(
                "UPDATE orders SET triggered_at=?,updated_at=? WHERE order_id=?",
                (_stamp(at), max(_stamp(order.updated_at or at), _stamp(at)), order_id),
            )
            self._journal(
                order.account_id,
                f"order:{order_id}:triggered",
                at,
                "order_triggered",
                symbol=order.symbol,
                details={"order_id": order_id},
            )
            return self._order(order_id)

    def mark(
        self,
        account_id: str,
        prices: Mapping[str, Decimal],
        fx_cny_per_usd: Decimal,
        at: datetime,
        mark_id: str | None = None,
        *,
        leverage: Decimal = Decimal(4),
        initial_margin_rate: Decimal | None = None,
        maintenance_rate: Decimal = Decimal("0.25"),
        source_url: str | None = None,
        fx_source: str | None = None,
        fx_observed_at: datetime | None = None,
        buying_power_usd: Decimal | None = None,
    ) -> NetWorth:
        at = _time(at)
        rate = _positive(fx_cny_per_usd, "USD/CNY mark")
        rate_at = _time(fx_observed_at or at)
        if rate_at > at:
            raise PortfolioError("FX mark observation is in the future")
        initial = (
            ONE / _leverage(leverage)
            if initial_margin_rate is None
            else _positive(initial_margin_rate, "initial margin rate")
        )
        maintenance = _positive(maintenance_rate, "maintenance margin rate")
        if initial > ONE or maintenance > ONE:
            raise PortfolioError("Margin requirement fractions cannot exceed 1")
        explicit_id = mark_id is not None
        mark_id = mark_id or at.replace(second=0, microsecond=0).isoformat()
        supplied = _prices(prices)
        with self._write():
            account = self._account_row(account_id)
            if at < _time(account["opened_at"]):
                raise PortfolioError("Valuation precedes account opening")
            previous = self._db.execute(
                "SELECT * FROM marks WHERE account_id=? AND mark_id=?",
                (account_id, mark_id),
            ).fetchone()
            if previous is not None and (explicit_id or _time(previous["at"]) > at):
                return _mark_row(previous["data"])
            prior = self._mark_price_row(account_id, at)
            price_map = self._known_prices(account_id, at) | supplied
            lots = self._lots_at(account_id, at)
            balance = self._balance_fields(account_id, at)
            equity_value, gross, net, unrealized, restricted = _market_values(lots, price_map)
            equity_usd = balance["cash_usd"] + equity_value
            opening_fx = Decimal(account["initial_fx_cny_per_usd"])
            initial_cny = Decimal(account["initial_cny"])
            initial_usd = Decimal(account["initial_usd"])
            security_basis = initial_usd + balance["net_converted_usd"]
            securities_pnl = (equity_usd - security_basis + balance["conversion_fees_usd"]) * opening_fx
            opening_conversion_residual = initial_cny - initial_usd * opening_fx
            equity_cny = balance["cash_cny"] + (equity_usd * rate + opening_conversion_residual)
            total_pnl = equity_cny - initial_cny
            fx_pnl = total_pnl - securities_pnl
            high_water = max(
                initial_cny,
                equity_cny,
                _mark_row(prior["data"]).high_water_equity_cny if prior else initial_cny,
            )
            reserved = self._reserved(account_id)
            margin_used = gross * initial
            maintenance_required = gross * maintenance
            mark = NetWorth(
                account_id=account_id,
                mark_id=mark_id,
                at=at,
                fx_cny_per_usd=rate,
                fx_source=fx_source or source_url,
                fx_source_url=source_url,
                fx_observed_at=rate_at,
                reserved_usd=reserved,
                cash_available_usd=balance["cash_usd"] - restricted - reserved,
                restricted_short_proceeds_usd=restricted,
                margin_loan_usd=max(ZERO, restricted - balance["cash_usd"]),
                equity_usd=equity_usd,
                equity_cny=equity_cny,
                total_pnl_cny=total_pnl,
                securities_pnl_cny=securities_pnl,
                fx_pnl_cny=fx_pnl,
                unrealized_pnl_usd=unrealized,
                gross_exposure_usd=gross,
                net_exposure_usd=net,
                margin_used_usd=margin_used,
                maintenance_required_usd=maintenance_required,
                margin_excess_usd=equity_usd - maintenance_required,
                buying_power_usd=(max(ZERO, (equity_usd - margin_used - reserved) / initial)
                                  if buying_power_usd is None else _nonnegative(buying_power_usd, "buying power")),
                high_water_equity_cny=high_water,
                drawdown=(high_water - equity_cny) / high_water,
                missing_symbols=tuple(sorted({lot.symbol for lot in lots if lot.symbol not in supplied})),
                **balance,
            )
            mark_data = asdict(mark)
            self._db.execute(
                "INSERT INTO marks VALUES (?,?,?,?,?) ON CONFLICT(account_id,mark_id) "
                "DO UPDATE SET at=excluded.at,data=excluded.data,prices=excluded.prices",
                (account_id, mark_id, _stamp(at), _json(mark_data), _json(price_map)),
            )
            self._update_performance(account_id, at, PerformancePoint.from_mark(mark_data), previous)
            return mark

    def latest_mark(self, account_id: str, *, as_of: datetime | None = None) -> NetWorth | None:
        with self._lock:
            self._account_row(account_id)
            row = self._mark_price_row(account_id, as_of or datetime.max.replace(tzinfo=UTC))
            return _mark_row(row["data"]) if row else None

    def net_worth_history(
        self, account_id: str, *, limit: int | None = None, start: datetime | None = None, end: datetime | None = None,
    ) -> list[NetWorth]:
        with self._lock:
            self._account_row(account_id)
            sql = "SELECT data,at,rowid FROM marks WHERE account_id=?"
            params: list[Any] = [account_id]
            if start is not None:
                sql += " AND at>=?"
                params.append(_stamp(start))
            if end is not None:
                sql += " AND at<=?"
                params.append(_stamp(end))
            sql += " ORDER BY at DESC,rowid DESC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(max(0, limit))
            return [_mark_row(row["data"]) for row in reversed(list(self._db.execute(sql, params)))]

    def _store_performance_day(self, account_id: str, summary: PerformanceDay) -> None:
        self._db.execute(
            "INSERT INTO performance_days VALUES (?,?,?) ON CONFLICT(account_id,day) "
            "DO UPDATE SET data=excluded.data",
            (account_id, summary.day.isoformat(), _json(asdict(summary))),
        )

    def _rebuild_performance(self, account_id: str | None = None, day: date | None = None) -> None:
        params: list = []
        conditions = []
        if account_id is not None:
            conditions.append("account_id=?")
            params.append(account_id)
        if day is not None:
            start, end = day_bounds(day)
            conditions.extend(("at>=?", "at<?"))
            params.extend((_stamp(start), _stamp(end)))
        archive_where = " WHERE " + " AND ".join(conditions) if conditions else ""
        if day is not None:
            self._db.execute(
                "DELETE FROM performance_days WHERE account_id=? AND day=?",
                (account_id, day.isoformat()),
            )
        elif account_id is not None:
            self._db.execute("DELETE FROM performance_days WHERE account_id=?", (account_id,))
        else:
            self._db.execute("DELETE FROM performance_days")
        cursor = self._db.execute(
            "SELECT account_id,data FROM marks" + archive_where + " ORDER BY account_id,at,rowid",
            params,
        )
        prior_account = None
        aggregate = None
        for stored in cursor:
            point = PerformancePoint.from_mark(json.loads(stored["data"]))
            if point is None:
                continue
            owner = stored["account_id"]
            if aggregate is not None and owner == prior_account and market_day(point.at) == aggregate.day:
                aggregate.append(point)
                continue
            if aggregate is not None:
                self._store_performance_day(prior_account, aggregate)
            prior_account, aggregate = owner, PerformanceDay.from_point(point)
        if aggregate is not None:
            self._store_performance_day(prior_account, aggregate)

    def _update_performance(
        self,
        account_id: str,
        at: datetime,
        point: PerformancePoint | None,
        previous: sqlite3.Row | None,
    ) -> None:
        day = market_day(at)
        if previous is not None:
            old_day = market_day(_time(previous["at"]))
            self._rebuild_performance(account_id, old_day)
            if day != old_day:
                self._rebuild_performance(account_id, day)
            return
        if point is None:
            return
        row = self._db.execute(
            "SELECT data FROM performance_days WHERE account_id=? AND day=?",
            (account_id, day.isoformat()),
        ).fetchone()
        if row is None:
            self._store_performance_day(account_id, PerformanceDay.from_point(point))
            return
        aggregate = PerformanceDay.from_row(json.loads(row["data"]))
        if at < aggregate.last.at:
            self._rebuild_performance(account_id, day)
            return
        aggregate.append(point)
        self._store_performance_day(account_id, aggregate)

    def rebuild_performance(self, account_id: str) -> None:
        with self._write():
            self._account_row(account_id)
            self._rebuild_performance(account_id)

    def performance_days(self, account_id: str) -> list[PerformanceDay]:
        """Read the full-history derived aggregates without loading the minute marks."""
        with self._lock:
            self._account_row(account_id)
            return [
                PerformanceDay.from_row(json.loads(row["data"]))
                for row in self._db.execute(
                    "SELECT data FROM performance_days WHERE account_id=? ORDER BY day",
                    (account_id,),
                )
            ]

    def convert_currency(
        self,
        account_id: str,
        conversion_id: str,
        from_currency: str,
        amount: Decimal,
        rate: Decimal,
        at: datetime,
        fee: Decimal = ZERO,
        *,
        source_url: str | None = None,
        fx_observed_at: datetime | None = None,
    ) -> CurrencyConversion:
        """Atomically exchange USD/CNY cash. The rate is CNY per USD and fees use the source currency."""
        if not conversion_id or from_currency not in {"USD", "CNY"}:
            raise PortfolioError("A conversion identifier and USD or CNY source currency are required")
        amount = _positive(amount, "conversion amount")
        rate = _positive(rate, "conversion USD/CNY rate")
        fee = _nonnegative(fee, "conversion fee")
        at = _time(at)
        observed = _time(fx_observed_at or at)
        if observed > at:
            raise PortfolioError("Conversion FX observation is in the future")
        usd_source = from_currency == "USD"
        credits = _positive(amount * rate if usd_source else amount / rate, "converted amount")
        receipt = CurrencyConversion(
            account_id,
            conversion_id,
            from_currency,
            "CNY" if usd_source else "USD",
            amount,
            credits,
            rate,
            fee,
            at,
            source_url,
            observed,
        )
        payload = {
            **asdict(receipt),
            "net_converted_usd": -amount if usd_source else credits,
            "conversion_fees_usd": fee if usd_source else ZERO,
            "conversion_fees_cny": ZERO if usd_source else fee,
        }
        key = f"currency:{conversion_id}"
        with self._write():
            previous = self._entry(account_id, key)
            if previous is not None:
                if json.loads(previous["details"]) != json.loads(_json(payload)):
                    raise PortfolioError("Conversion ID is already bound to different terms")
                return receipt
            account = self._account_row(account_id)
            previous_time = self._db.execute(
                "SELECT at FROM journal WHERE account_id=? ORDER BY at DESC,seq DESC LIMIT 1",
                (account_id,),
            ).fetchone()
            if previous_time and at < _time(previous_time["at"]):
                raise PortfolioError("Conversion cannot precede the latest account transaction")
            if usd_source:
                _, _, _, _, restricted = _market_values(self._lots(account_id), {})
                available = Decimal(account["cash_usd"]) - restricted - self._reserved(account_id)
            else:
                available = Decimal(account["cash_cny"])
            debit = amount + fee
            if debit > available:
                raise InsufficientBuyingPower(f"Not enough available {from_currency} cash for conversion")
            self._journal(
                account_id,
                key,
                at,
                "currency_conversion",
                -debit if usd_source else credits,
                details=payload,
                cash_delta_cny=credits if usd_source else -debit,
            )
        return receipt

    def record_charge(
        self,
        account_id: str,
        charge_id: str,
        amount_usd: Decimal,
        at: datetime,
        *,
        reason: str = "",
        category: str = "charge",
        symbol: str | None = None,
    ) -> Decimal:
        amount = _nonnegative(amount_usd, "charge")
        if category not in {
            "charge",
            "borrow_fees_usd",
            "margin_interest_usd",
            "commissions_usd",
            "forward_funding_usd",
        }:
            raise PortfolioError("Unsupported charge category")
        at = _time(at)
        with self._write():
            account = self._account_row(account_id)
            if at < _time(account["opened_at"]):
                raise PortfolioError("Charge precedes account opening")
            existing = self._entry(account_id, f"charge:{charge_id}")
            if existing is not None:
                return -Decimal(existing["cash_delta_usd"])
            details = {"reason": reason}
            if category != "charge":
                details[category] = amount
            self._journal(
                account_id,
                f"charge:{charge_id}",
                at,
                "charge",
                -amount,
                _symbol(symbol) if symbol else None,
                details,
            )
            return amount

    def record_risk_event(
        self, account_id: str, event_id: str, at: datetime, reason: str, details: dict
    ) -> bool:
        at = _time(at)
        if not event_id or not reason:
            raise PortfolioError("Risk events require an identifier and a reason")
        key = f"risk:{event_id}"
        with self._write():
            row = self._account_row(account_id)
            if at < _time(row["opened_at"]):
                raise PortfolioError("Risk event precedes account opening")
            if self._entry(account_id, key) is not None:
                return False
            self._journal(account_id, key, at, "risk_event", details={"reason": reason, **details})
            return True

    def observe_risk_equity(self, account_id: str, equity: Decimal | None, baseline: Decimal, at: datetime) -> Decimal:
        """Track peaks seen by execution even when a minute already has a chart mark."""
        stamp = _stamp(at)
        with self._lock:
            row = self._db.execute(
                "SELECT equity_cny,at FROM risk_high_water WHERE account_id=?", (account_id,),
            ).fetchone()
            if row is not None and row["at"] > stamp:
                return baseline
            high = max(baseline, Decimal(row["equity_cny"]) if row else baseline)
            if equity is None or equity <= high:
                return high
            with self._write():
                self._db.execute(
                    "INSERT INTO risk_high_water VALUES (?,?,?) ON CONFLICT(account_id) "
                    "DO UPDATE SET equity_cny=excluded.equity_cny,at=excluded.at",
                    (account_id, _number(equity), stamp),
                )
            return equity

    def risk_state(self, account_id: str):
        from portfolio.risk_state import RiskState

        entries = self.journal(account_id, category="risk_state", limit=1)
        if not entries:
            return RiskState()
        data = entries[-1].details
        anchor = data.get("recovery_equity_cny")
        return RiskState(
            data["state"],
            data["reason"],
            entries[-1].at,
            Decimal(anchor) if anchor is not None else None,
            data.get("reviewer"),
            data.get("operator_note"),
        )

    def transition_risk(self, account_id: str, expected, next_state, at: datetime) -> None:
        at = _time(at)
        with self._write():
            if self.risk_state(account_id) != expected:
                raise PortfolioError("Account risk state changed since review")
            if expected.since and at < expected.since:
                raise PortfolioError("Risk transition precedes its previous state")
            previous_count = self._db.execute(
                "SELECT COUNT(*) FROM journal WHERE account_id=? AND category='risk_state'",
                (account_id,),
            ).fetchone()[0]
            self._journal(
                account_id,
                f"risk-state:{previous_count + 1}",
                at,
                "risk_state",
                details={
                    "previous": expected.state,
                    "state": next_state.state,
                    "reason": next_state.reason,
                    "recovery_equity_cny": next_state.recovery_equity_cny,
                    "reviewer": next_state.reviewer,
                    "operator_note": next_state.operator_note,
                },
            )

    def trail_watermark(self, account_id: str, lot_id: str, ratio: Decimal, *, long: bool) -> Decimal:
        ratio = _positive(ratio, "trailing mark ratio")
        with self._lock:
            current = self._db.execute(
                "SELECT favorable_ratio FROM risk_trails WHERE account_id=? AND lot_id=?",
                (account_id, lot_id),
            ).fetchone()
            previous = Decimal(current[0]) if current else ONE
            favorable = max(previous, ratio) if long else min(previous, ratio)
            if current is None or favorable != previous:
                with self._write():
                    self._db.execute(
                        "INSERT INTO risk_trails VALUES (?,?,?) ON CONFLICT (account_id,lot_id) "
                        "DO UPDATE SET favorable_ratio=excluded.favorable_ratio",
                        (account_id, lot_id, _number(favorable)),
                    )
            return favorable

    @staticmethod
    def _tiered_cost(loan: Decimal, base: Decimal, tiers: tuple[tuple[Decimal, Decimal], ...]) -> Decimal:
        cost = ZERO
        lower = ZERO
        rate = base
        for threshold, next_rate in tiers:
            cost += max(ZERO, min(loan, threshold) - lower) * rate
            lower, rate = threshold, next_rate
        return cost + max(ZERO, loan - lower) * rate

    def _financing_exposure(
        self,
        account_id: str,
        at: datetime,
        annual_margin: Decimal,
        annual_borrow: Mapping[str, Decimal],
        fallback: Decimal | None,
        prices: Mapping[str, Decimal],
        tiers: tuple[tuple[Decimal, Decimal], ...],
    ) -> tuple[Decimal, Decimal, Decimal, Decimal, set[str]]:
        lots = self._lots_at(account_id, at)
        known = self._known_prices(account_id, at) | dict(prices)
        _, _, _, _, restricted = _market_values(lots, known)
        cash = self._balance_fields(account_id, at)["cash_usd"]
        loan = max(ZERO, restricted - cash)
        borrow = funding = ZERO
        missing = set()
        for lot in lots:
            value = abs(lot.quantity) * known.get(lot.symbol, lot.cost) * lot.multiplier
            if lot.instrument_type == "synthetic_forward":
                funding += value * annual_margin
            if lot.quantity < ZERO and lot.instrument_type not in _DERIVATIVES:
                rate = annual_borrow.get(lot.symbol, fallback)
                if rate is None:
                    missing.add(lot.symbol)
                else:
                    borrow += value * rate
        return loan, self._tiered_cost(loan, annual_margin, tiers), borrow, funding, missing

    def _financing_intervals(self, account_id: str, start: datetime, end: datetime):
        changes = self._db.execute(
            "SELECT DISTINCT at FROM journal WHERE account_id=? AND at>? AND at<? "
            "AND (cash_delta_usd!='0' OR category IN ('fill','split')) ORDER BY at",
            (account_id, _stamp(start), _stamp(end)),
        )
        prior = start
        for row in changes:
            boundary = _time(row["at"])
            yield prior, boundary
            prior = boundary
        if end > prior:
            yield prior, end

    def record_daily_financing(
        self,
        account_id: str,
        day: date,
        at: datetime,
        margin_rate: Decimal,
        borrow_rates: Mapping[str, Decimal],
        prices: Mapping[str, Decimal] | None = None,
        *,
        default_borrow_rate: Decimal | None = None,
        days_per_year: Decimal = Decimal(365),
        intraday_accrual: bool = False,
        margin_apr_tiers: Mapping[Decimal, Decimal] | None = None,
    ) -> Financing:
        """Post one daily charge. Optional actual-time accrual uses pre-segment marks and cash states."""
        at = _time(at)
        annual_margin = _nonnegative(margin_rate, "annual margin rate")
        annual_borrow = {
            _symbol(symbol): _nonnegative(rate, "annual borrow rate") for symbol, rate in borrow_rates.items()
        }
        fallback = (
            _nonnegative(default_borrow_rate, "default borrow rate")
            if default_borrow_rate is not None
            else None
        )
        year = _positive(days_per_year, "day-count basis")
        tiers = tuple(
            sorted(
                (
                    _nonnegative(threshold, "USD margin tier threshold"),
                    _nonnegative(apr, "annual margin tier rate"),
                )
                for threshold, apr in (margin_apr_tiers or {}).items()
            )
        )
        supplied = _prices(prices)
        with self._write():
            account = self._account_row(account_id)
            if at < _time(account["opened_at"]):
                raise PortfolioError("Financing cutoff precedes account opening")
            old = self._db.execute(
                "SELECT data FROM financing WHERE account_id=? AND day=?",
                (account_id, day.isoformat()),
            ).fetchone()
            if old:
                return self._financing_from_json(old["data"])
            loan, annual_interest, annual_stock_borrow, annual_forward, missing = self._financing_exposure(
                account_id,
                at,
                annual_margin,
                annual_borrow,
                fallback,
                supplied,
                tiers,
            )
            interest, borrow, forward_funding = (
                annual_interest / year,
                annual_stock_borrow / year,
                annual_forward / year,
            )
            method = "daily"
            if intraday_accrual:
                method = "intraday"
                date_open = _time(datetime.combine(day, time.min, _EASTERN))
                next_day = _time(datetime.combine(day + timedelta(days=1), time.min, _EASTERN))
                start = max(date_open, _time(account["opened_at"]))
                if at < start or at > next_day:
                    raise PortfolioError("Intraday financing cutoff is outside the Eastern calendar day")
                interest = borrow = forward_funding = ZERO
                missing.clear()
                for start_at, end_at in self._financing_intervals(account_id, start, at):
                    _, annual_interest, annual_stock_borrow, annual_forward, missing_at = (
                        self._financing_exposure(
                            account_id,
                            start_at,
                            annual_margin,
                            annual_borrow,
                            fallback,
                            {},
                            tiers,
                        )
                    )
                    micros = (end_at - start_at) // timedelta(microseconds=1)
                    fraction = Decimal(micros) / Decimal(86_400_000_000)
                    interest += annual_interest * fraction / year
                    borrow += annual_stock_borrow * fraction / year
                    forward_funding += annual_forward * fraction / year
                    missing |= missing_at
            record = Financing(
                account_id,
                day,
                at,
                loan,
                interest,
                borrow,
                forward_funding,
                tuple(sorted(missing)),
                method,
            )
            self._db.execute(
                "INSERT INTO financing VALUES (?,?,?)", (account_id, day.isoformat(), _json(asdict(record)))
            )
            self._journal(
                account_id,
                f"financing:{day.isoformat()}",
                at,
                "financing",
                -(interest + borrow + forward_funding),
                details={
                    "day": day,
                    "margin_loan_usd": loan,
                    "margin_interest_usd": interest,
                    "borrow_fees_usd": borrow,
                    "forward_funding_usd": forward_funding,
                    "missing_borrow_rates": sorted(missing),
                    "annual_margin_rate": annual_margin,
                    "annual_borrow_rates": annual_borrow,
                    "margin_apr_tiers": tiers,
                    "method": method,
                },
            )
            return record

    @staticmethod
    def _financing_from_json(data: str) -> Financing:
        row = json.loads(data)
        row.setdefault("forward_funding_usd", "0")
        for field in ("margin_loan_usd", "margin_interest_usd", "borrow_fees_usd", "forward_funding_usd"):
            row[field] = Decimal(row[field])
        row["day"] = date.fromisoformat(row["day"])
        row["at"] = _time(row["at"])
        row["missing_borrow_rates"] = tuple(row["missing_borrow_rates"])
        return Financing(**row)

    def financing_history(self, account_id: str) -> list[Financing]:
        with self._lock:
            self._account_row(account_id)
            return [
                self._financing_from_json(row["data"])
                for row in self._db.execute(
                    "SELECT data FROM financing WHERE account_id=? ORDER BY day", (account_id,)
                )
            ]

    def apply_split(
        self,
        account_id: str,
        action_id: str,
        symbol: str,
        ratio: Decimal,
        at: datetime,
        *,
        cash_in_lieu_price: Decimal | None = None,
        cash_paid_at: datetime | None = None,
        whole_shares_only: bool = False,
        observed_at: datetime | None = None,
    ) -> bool:
        symbol, at = _symbol(symbol), _time(at)
        ratio = _positive(ratio, "split ratio")
        with self._write():
            account = self._account_row(account_id)
            if at < _time(account["opened_at"]):
                raise PortfolioError("Split precedes account opening")
            original = self._entry(account_id, f"split:{action_id}")
            if original is not None:
                if original["symbol"] != symbol:
                    raise PortfolioError("Split ID is already attached to another symbol")
                details = json.loads(original["details"])
                if observed_at is not None and "quantity_step" not in details:
                    correction_id = f"split-precision:{action_id}"
                    correction = self._entry(account_id, correction_id)
                    if correction is None:
                        self._repair_legacy_split(account_id, action_id, symbol, at, observed_at, whole_shares_only)
                        correction = self._entry(account_id, correction_id)
                    if correction is not None:
                        details = json.loads(correction["details"])
                if cash_in_lieu_price is not None:
                    self._settle_split(account_id, action_id, symbol, details, cash_in_lieu_price, cash_paid_at or at, at)
                return False
            retrospective = self._later_economic_event(account_id, at, symbol)
            for order in self.orders(account_id, ACTIVE_STATUSES):
                if order.symbol == symbol and order.submitted_at <= at and not order.broker_order_id:
                    self._finish(order, at, "Corporate action changed the order's share terms", "canceled")
            eligible = self._lots_at(account_id, at) if retrospective else self._lots(account_id, symbol)
            step = ONE if whole_shares_only else QUANTITY_STEP
            adjusted, remainder, basis = _split_lots(eligible, symbol, ratio, step)
            details = {"ratio": ratio, "quantity_step": step, "unsettled_quantity": remainder,
                       "unsettled_basis_usd": basis}
            self._journal(account_id, f"split:{action_id}", at, "split", symbol=symbol, details=details)
            if retrospective:
                adjusted = self._replay_lots(account_id, symbol=symbol, correct_realized=True)
            self._store_lots(account_id, symbol, adjusted)
            if cash_in_lieu_price is not None:
                self._settle_split(account_id, action_id, symbol, details, cash_in_lieu_price, cash_paid_at or at, at)
            return True

    def _repair_legacy_split(self, account_id, action_id, symbol, effective_at, observed_at, whole_shares_only) -> None:
        observed_at = _time(observed_at)
        if observed_at < effective_at or self._later_economic_event(account_id, observed_at, symbol):
            raise PortfolioError("Invalid observation time for split precision repair")
        newer = self._db.execute(
            "SELECT 1 FROM journal WHERE account_id=? AND symbol=? AND category='split' AND at>? LIMIT 1",
            (account_id, symbol, _stamp(effective_at)),
        ).fetchone()
        if newer or any(order.symbol == symbol for order in self.orders(account_id, ACTIVE_STATUSES)):
            return
        step = ONE if whole_shares_only else QUANTITY_STEP
        lots = self._lots(account_id, symbol)
        trimmed, remainder, basis = _split_lots(lots, symbol, ONE, step)
        if not remainder and trimmed == lots:
            return
        self._journal(account_id, f"split-precision:{action_id}", observed_at, "split", symbol=symbol,
                      details={"ratio": ONE, "quantity_step": step, "unsettled_quantity": remainder,
                               "unsettled_basis_usd": basis, "repaired_split_id": action_id})
        self._store_lots(account_id, symbol, trimmed)

    def _settle_split(self, account_id, action_id, symbol, details, price, paid_at, effective_at) -> None:
        quantity = Decimal(details.get("unsettled_quantity", "0"))
        entry = f"split-cash:{action_id}"
        if not quantity or self._entry(account_id, entry) is not None:
            return
        paid_at = _time(paid_at)
        if paid_at < effective_at:
            raise PortfolioError("Cash in lieu precedes the split")
        price = _positive(price, "cash in lieu price")
        proceeds = quantity * price
        self._journal(account_id, entry, paid_at, "split_cash_in_lieu", proceeds, symbol,
                      {"split_id": action_id, "quantity": quantity, "price": price,
                       "realized_pnl_usd": proceeds - Decimal(details["unsettled_basis_usd"])})

    def apply_dividend(
        self,
        account_id: str,
        action_id: str,
        symbol: str,
        amount_per_share: Decimal,
        at: datetime,
        *,
        ex_at: datetime | None = None,
    ) -> Decimal:
        at, symbol = _time(at), _symbol(symbol)
        ex_at = _time(ex_at or at)
        amount = _nonnegative(amount_per_share, "dividend per share")
        if ex_at > at:
            raise PortfolioError("Dividend entitlement date follows payment")
        with self._write():
            account = self._account_row(account_id)
            if at < _time(account["opened_at"]):
                raise PortfolioError("Dividend payment precedes account opening")
            existing = self._entry(account_id, f"dividend:{action_id}")
            if existing is not None:
                return Decimal(existing["cash_delta_usd"])
            qualifying = sum(
                (
                    lot.quantity * lot.multiplier
                    for lot in self._lots_at(account_id, ex_at)
                    if lot.symbol == symbol and lot.instrument_type not in _DERIVATIVES
                ),
                ZERO,
            )
            delta = qualifying * amount
            self._journal(
                account_id,
                f"dividend:{action_id}",
                at,
                "dividend",
                delta,
                symbol,
                {"ex_at": ex_at, "quantity": qualifying, "amount_per_share": amount},
            )
            return delta

    def journal(
        self, account_id: str, *, limit: int | None = None, category: str | None = None
    ) -> list[JournalEntry]:
        with self._lock:
            self._account_row(account_id)
            sql = "SELECT * FROM journal WHERE account_id=?"
            params: list[Any] = [account_id]
            if category is not None:
                sql += " AND category=?"
                params.append(category)
            sql += " ORDER BY at DESC,seq DESC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(max(0, limit))
            return [
                JournalEntry(
                    row["entry_id"],
                    row["account_id"],
                    _time(row["at"]),
                    row["category"],
                    row["symbol"],
                    Decimal(row["cash_delta_usd"]),
                    json.loads(row["details"]),
                    Decimal(row["cash_delta_cny"]),
                )
                for row in reversed(list(self._db.execute(sql, params)))
            ]
