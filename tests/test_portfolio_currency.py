import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from portfolio.ledger import InsufficientBuyingPower, PortfolioError, PortfolioLedger
from portfolio.types import OrderRequest

OPENING = datetime(2026, 11, 25, 14, 30, tzinfo=UTC)


def test_currency_conversions_are_durable_and_keep_security_pnl_separate(tmp_path):
    path = tmp_path / "currency.sqlite3"
    ledger = PortfolioLedger(path)
    ledger.open_account("A", Decimal(8), OPENING)
    sold_at = OPENING + timedelta(minutes=1)
    sold = ledger.convert_currency("A", "usd-cny", "USD", Decimal(100), Decimal(8), sold_at, Decimal(1))
    assert sold.converted_amount == 800
    assert (
        ledger.convert_currency("A", "usd-cny", "USD", Decimal(100), Decimal(8), sold_at, Decimal(1)) == sold
    )
    with pytest.raises(PortfolioError, match="bound to different terms"):
        ledger.convert_currency("A", "usd-cny", "USD", Decimal(101), Decimal(8), sold_at)
    ledger.close()

    restored = PortfolioLedger(path)
    try:
        cash = restored.account("A")
        assert (cash.cash_usd, cash.cash_cny) == (1149, 800)
        first = restored.mark("A", {}, Decimal(8), sold_at)
        assert (first.equity_cny, first.securities_pnl_cny, first.fx_pnl_cny) == (9992, 0, -8)
        bought_at = sold_at + timedelta(minutes=1)
        restored.convert_currency("A", "cny-usd", "CNY", Decimal(400), Decimal(8), bought_at, Decimal(8))
        next_mark = restored.mark("A", {}, Decimal(8), bought_at)
        assert (next_mark.cash_usd, next_mark.cash_cny, next_mark.net_converted_usd) == (1199, 392, -50)
        assert (next_mark.equity_cny, next_mark.securities_pnl_cny, next_mark.fx_pnl_cny) == (9984, 0, -16)
        assert (next_mark.conversion_fees_usd, next_mark.conversion_fees_cny) == (1, 8)
        moves = [event for event in restored.journal("A") if event.category == "currency_conversion"]
        assert [(event.cash_delta_usd, event.cash_delta_cny) for event in moves] == [(-101, 800), (50, -408)]
    finally:
        restored.close()


def test_cny_cash_cannot_fund_usd_orders_without_conversion():
    ledger = PortfolioLedger()
    try:
        ledger.open_account("A", Decimal(8), OPENING)
        now = OPENING + timedelta(minutes=1)
        ledger.convert_currency("A", "usd-cny", "USD", Decimal(1000), Decimal(8), now)
        snapshot = ledger.mark("A", {}, Decimal(8), now, leverage=Decimal(1))
        assert (snapshot.cash_cny, snapshot.equity_cny, snapshot.buying_power_usd) == (8000, 10000, 250)
        with pytest.raises(InsufficientBuyingPower, match="available CNY"):
            ledger.convert_currency("A", "bad", "CNY", Decimal(8000), Decimal(8), now, Decimal(1))
        with pytest.raises(InsufficientBuyingPower, match="available initial margin"):
            ledger.reserve_order(
                OrderRequest(
                    "stock-buy", "A", "SPY", Decimal(5), "market", now, Decimal(100), leverage=Decimal(1)
                )
            )
        assert ledger.account("A").cash_cny == 8000
    finally:
        ledger.close()


def test_intraday_margin_interest_is_tiered_and_only_charged_while_borrowed():
    ledger = PortfolioLedger()
    try:
        ledger.open_account("A", Decimal(8), OPENING)
        entry_at = OPENING + timedelta(minutes=30)
        entry = OrderRequest("buy", "A", "SPY", Decimal(20), "market", entry_at, Decimal(100))
        ledger.reserve_order(entry)
        ledger.apply_fill(entry.order_id, "buy-fill", entry.quantity, Decimal(100), entry_at)
        exit_at = entry_at + timedelta(hours=6)
        close = OrderRequest(
            "sell", "A", "SPY", Decimal(-20), "market", exit_at, Decimal(100), reduce_only=True
        )
        ledger.reserve_order(close)
        result = ledger.apply_fill(close.order_id, "sale-fill", close.quantity, Decimal(100), exit_at)
        assert result.closed_quantity == 20 and result.realized_pnl_usd == 0

        at = exit_at + timedelta(hours=2)
        financing = ledger.record_daily_financing(
            "A",
            OPENING.date(),
            at,
            Decimal(".12"),
            {},
            intraday_accrual=True,
            margin_apr_tiers={Decimal(500): Decimal(".24")},
        )
        assert financing.margin_loan_usd == 0  # Outstanding at end of period.
        assert financing.method == "intraday"
        assert financing.margin_interest_usd == Decimal(30) / 365
        assert ledger.record_daily_financing("A", OPENING.date(), at, Decimal(0), {}) == financing
        assert ledger.account("A").margin_interest_usd == financing.margin_interest_usd
    finally:
        ledger.close()


def test_schema_v4_fifo_backfill_preserves_break_even_closures(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    ledger = PortfolioLedger(path)
    try:
        ledger.open_account("A", Decimal(8), OPENING)
        initial = OrderRequest("old-buy", "A", "SPY", Decimal(2), "market", OPENING, Decimal(100))
        ledger.reserve_order(initial)
        ledger.apply_fill(initial.order_id, "old-buy-fill", initial.quantity, Decimal(100), OPENING)
        later = OPENING + timedelta(minutes=1)
        close = OrderRequest(
            "old-sell", "A", "SPY", Decimal(-1), "market", later, Decimal(100), reduce_only=True
        )
        ledger.reserve_order(close)
        ledger.apply_fill(close.order_id, "old-sell-fill", close.quantity, Decimal(100), later)
    finally:
        ledger.close()

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE fills DROP COLUMN closed_quantity")
        db.execute("ALTER TABLE fills DROP COLUMN multiplier")
        db.execute("ALTER TABLE fills DROP COLUMN received_at")
        db.execute(
            "UPDATE journal SET details=json_remove(details,'$.closed_quantity','$.multiplier','$.received_at')"
        )
        db.execute("PRAGMA user_version=4")

    migrated = PortfolioLedger(path)
    try:
        opened, closed = migrated.fills("A")
        assert (opened.closed_quantity, closed.closed_quantity, closed.realized_pnl_usd) == (0, 1, 0)
        assert closed.received_at is None  # Legacy observations have no verifiable receipt time.
        assert migrated.positions("A")[0].quantity == 1
        assert migrated.account("A").cash_usd == 1150
    finally:
        migrated.close()
