from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from portfolio.ledger import InsufficientBuyingPower, PortfolioError, PortfolioLedger
from portfolio.types import OrderRequest

START = datetime(2025, 4, 2, 14, 0, tzinfo=UTC)
TICK = timedelta(minutes=1)


def request(order_id, quantity, price, *, account="main", symbol="SPY", at=START, **extra):
    return OrderRequest(
        order_id,
        account,
        symbol,
        D(str(quantity)),
        extra.pop("order_type", "market"),
        at,
        D(str(price)),
        **extra,
    )


def bought(ledger, order_id, quantity, price, *, at=START, **extra):
    order = ledger.reserve_order(request(order_id, quantity, price, at=at, **extra))
    return ledger.apply_fill(order.order_id, f"fill-{order.order_id}", D(str(quantity)), D(str(price)), at)


@pytest.fixture
def ledger(tmp_path):
    store = PortfolioLedger(tmp_path / "portfolio.sqlite")
    store.open_account(
        "main", D(8), START, source_url="https://example.invalid/fx", fx_observed_at=START - TICK
    )
    yield store
    store.close()


def test_fifo_partial_fill_idempotence_decimal_fx_and_minute_marks(ledger):
    opening = ledger.open_account("main", D("8.2"), START + TICK)
    assert opening.initial_cny == D(10000)
    assert opening.initial_usd == D(1250)
    assert opening.initial_fx_cny_per_usd == D(8)
    assert opening.initial_fx_observed_at == START - TICK
    order = ledger.reserve_order(request("buy-1", 10, 50))
    assert order.reserved_usd == D(125)
    assert ledger.reserve_order(request("buy-1", "10.00", "50.0")) == order
    first = ledger.apply_fill("buy-1", "buy-fill-1", D(4), D(50), START + TICK, D(1))
    replay = ledger.apply_fill("buy-1", "buy-fill-1", D(4), D(50), START + TICK, D(1))
    assert replay == first
    pending = ledger.order("buy-1")
    assert (pending.status, pending.remaining, pending.reserved_usd) == ("partially_filled", D(6), D(75))
    with pytest.raises(PortfolioError, match="already bound"):
        ledger.apply_fill("buy-1", "buy-fill-1", D(3), D(50), START + TICK, D(1))
    with pytest.raises(PortfolioError, match="exceeds"):
        ledger.apply_fill("buy-1", "overfill", D(7), D(51), START + TICK)
    ledger.apply_fill("buy-1", "buy-fill-2", D(6), D(52), START + TICK * 2, D(1), reference_price=D(51))
    assert (ledger.order("buy-1").filled_quantity, ledger.order("buy-1").filled_notional) == (D(10), D(512))
    assert (ledger.positions("main")[0].quantity, ledger.positions("main")[0].average_cost) == (
        D(10),
        D("51.2"),
    )
    ledger.reserve_order(request("sell-1", -5, 60, at=START + TICK * 3, reduce_only=True))
    sale = ledger.apply_fill("sell-1", "sale", D(-5), D(60), START + TICK * 3, D(1))
    assert sale.realized_pnl_usd == D(48)
    assert ledger.fills("main", limit=1) == [sale]
    position = ledger.positions("main")[0]
    assert (position.quantity, position.average_cost, position.realized_pnl) == (D(5), D(52), D(48))
    at = START + TICK * 4
    mark = ledger.mark("main", {"SPY": D(70)}, D("8.2"), at)
    assert mark.cash_usd == D(1035)
    assert mark.equity_usd == D(1385)
    assert mark.equity_cny == D(11357)
    assert mark.securities_pnl_cny == D(1080)
    assert mark.fx_pnl_cny == D(277)
    assert mark.unrealized_pnl_usd == D(90)
    assert (mark.commissions_usd, mark.slippage_usd) == (D(3), D(6))
    later = ledger.mark("main", {"SPY": D(65)}, D("8.2"), at + timedelta(seconds=15))
    assert later.drawdown > 0
    assert later.high_water_equity_cny == mark.equity_cny
    assert ledger.net_worth_history("main") == [later]


def test_restricted_short_proceeds_and_financing_survive_restart(tmp_path):
    path = tmp_path / "account.sqlite"
    ledger = PortfolioLedger(path)
    ledger.open_account("main", D(8), START)
    bought(ledger, "short", -40, 50, symbol="NVDA")
    bought(ledger, "long", 30, 75, symbol="SPY", at=START + TICK)
    before = ledger.mark("main", {"SPY": D(75), "NVDA": D(50)}, D(8), START + timedelta(hours=5))
    assert (before.cash_usd, before.restricted_short_proceeds_usd) == (D(1000), D(2000))
    assert before.cash_available_usd == D(-1000)
    assert before.margin_loan_usd == D(1000)
    assert before.gross_exposure_usd == D(4250)
    end1 = START + timedelta(hours=6)
    first = ledger.record_daily_financing("main", end1.date(), end1, D("0.365"), {"NVDA": D("0.365")})
    assert (first.margin_interest_usd, first.borrow_fees_usd) == (D(1), D(2))
    ledger.close()

    reopened = PortfolioLedger(path)
    try:
        assert reopened.record_daily_financing("main", end1.date(), end1, D(0), {}) == first
        end2 = end1 + timedelta(days=1)
        second = reopened.record_daily_financing("main", end2.date(), end2, D("0.365"), {"NVDA": D("0.365")})
        assert second.margin_loan_usd == D(1003)
        assert second.margin_interest_usd == D("1.003")
        assert reopened.account("main").borrow_fees_usd == D(4)
        assert reopened.financing_history("main") == [first, second]
        backup = reopened.backup(tmp_path / "backup.sqlite")
    finally:
        reopened.close()
    copied = PortfolioLedger(backup)
    try:
        assert copied.account("main").cash_usd == D("993.997")
        assert copied.latest_mark("main") == before
    finally:
        copied.close()


def test_signed_corporate_actions_deduplicated_and_use_entitlement(ledger):
    bought(ledger, "short", -3, 80, symbol="NVDA")
    ledger.reserve_order(request("cover-open", 1, 75, symbol="NVDA", reduce_only=True))
    at = START + TICK
    assert ledger.apply_split("main", "2025-nvda-split", "NVDA", D(2), at)
    assert not ledger.apply_split("main", "2025-nvda-split", "NVDA", D(2), at)
    assert ledger.order("cover-open").status == "canceled"
    position = ledger.positions("main")[0]
    assert (position.quantity, position.average_cost) == (D(-6), D(40))
    bought(ledger, "cover", 6, 41, symbol="NVDA", at=at + TICK, reduce_only=True)
    assert ledger.positions("main") == []
    pay_at = at + timedelta(days=5)
    assert ledger.apply_dividend("main", "accrue", "NVDA", D("0.10"), pay_at, ex_at=at) == D("-0.60")
    assert ledger.apply_dividend("main", "accrue", "NVDA", D("0.10"), pay_at, ex_at=at) == D("-0.60")
    assert ledger.account("main").dividends_usd == D("-0.60")


def test_concurrent_reservation_is_atomic_across_connections(tmp_path):
    path = tmp_path / "portfolio.sqlite"
    first = PortfolioLedger(path)
    second = PortfolioLedger(path)
    first.open_account("main", D(8), START)

    def submit(store, order_id):
        try:
            store.reserve_order(request(order_id, 30, 100))
        except InsufficientBuyingPower:
            return "rejected"
        return "reserved"

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(submit, first, "one"), pool.submit(submit, second, "two")]
            assert sorted(future.result() for future in results) == ["rejected", "reserved"]
        assert first.account("main").reserved_usd == D(750)
        assert len(second.orders("main")) == 1
    finally:
        first.close()
        second.close()


def test_broker_intents_and_derivative_contracts_remain_distinct(ledger):
    order = ledger.reserve_order(
        request(
            "remote",
            1,
            40,
            extended_hours=True,
            order_type="limit",
            limit_price=D(40),
            external_client_id="id-1",
        )
    )
    assert (
        ledger.set_order_remote_intent(order.order_id, "submit_intent", START).broker_intent
        == "submit_intent"
    )
    assert (
        ledger.set_order_remote_intent(order.order_id, "submit_unknown", START + TICK).broker_order_id is None
    )
    broker_order = ledger.update_order_broker(order.order_id, "remote-id-1", "new", START + TICK)
    assert broker_order.broker_intent is None
    assert ledger.set_order_remote_intent(order.order_id, "cancel_requested", START + TICK).cancel_requested
    remote = ledger.update_order_broker(order.order_id, "remote-id-1", "canceled", START + TICK)
    assert remote.cancel_requested and remote.broker_status == "canceled"
    assert ledger.cancel_order(order.order_id, START + TICK, "confirmed").status == "canceled"
    assert ledger.account("main").reserved_usd == 0

    bought(
        ledger, "derivative", 1, 50, symbol="US500", multiplier=D(10), instrument_type="synthetic_derivative"
    )
    mark = ledger.mark("main", {"US500": D(60)}, D(8), START + TICK * 2)
    assert (mark.cash_usd, mark.equity_usd, mark.gross_exposure_usd) == (D(1250), D(1350), D(600))
    bought(
        ledger,
        "derivative-close",
        -1,
        55,
        symbol="US500",
        multiplier=D(10),
        instrument_type="synthetic_derivative",
        at=START + TICK * 3,
        reduce_only=True,
    )
    assert ledger.account("main").cash_usd == D(1300)


def test_shadow_forward_accrues_funding_on_exposure_without_short_proceeds(ledger):
    ledger.open_account("shadow-x", D(8), START, kind="shadow")
    bought(
        ledger,
        "forward",
        -10,
        100,
        account="shadow-x",
        instrument_type="synthetic_forward",
    )
    day_end = START + timedelta(hours=7)
    mark = ledger.mark("shadow-x", {"SPY": D(90)}, D(8), day_end - TICK, leverage=D(8))
    assert mark.cash_usd == D(1250)
    assert mark.equity_usd == D(1350)
    assert mark.gross_exposure_usd == D(900)
    assert mark.net_exposure_usd == D(-900)
    assert mark.margin_loan_usd == mark.restricted_short_proceeds_usd == 0
    funding = ledger.record_daily_financing("shadow-x", day_end.date(), day_end, D("0.365"), {})
    assert funding.margin_interest_usd == funding.borrow_fees_usd == 0
    assert funding.forward_funding_usd == D("0.9")
    assert ledger.account("shadow-x").cash_usd == D("1249.1")
    assert ledger.account("main").cash_usd == D(1250)


def test_late_broker_fill_replays_fifo_and_realized_pnl(ledger):
    source = "https://example.invalid/reference"
    parent = ledger.reserve_order(request("external-entry", 2, 100, stop_loss_pct=D(0)))
    assert parent.stop_loss_pct is None
    ledger.apply_fill("external-entry", "later-buy", D(1), D(110), START + TICK * 2)
    sale = bought(ledger, "subsequent-sell", -1, 130, at=START + TICK * 3, reduce_only=True)
    assert sale.realized_pnl_usd == D(20)
    ledger.apply_fill(
        "external-entry",
        "previous-buy",
        D(1),
        D(100),
        START + TICK,
        allow_over_margin=True,
        allow_late=True,
    )
    assert ledger.fill_by_id("main", sale.fill_id).realized_pnl_usd == D(30)
    assert ledger.account("main").realized_pnl_usd == D(30)
    assert ledger.positions("main")[0].average_cost == D(110)
    observed = START + TICK * 3
    mark = ledger.mark(
        "main",
        {"SPY": D(120)},
        D(8),
        observed + TICK,
        fx_source="reference",
        source_url=source,
        fx_observed_at=observed,
    )
    assert mark.fx_source_url == source
    assert mark.fx_observed_at == observed
