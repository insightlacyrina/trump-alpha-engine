from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from portfolio.broker import PAPER_ENDPOINT, AlpacaPaperBroker, ShadowBroker
from portfolio.engine import ExecutionRejected, PortfolioEngine, RiskLimits
from portfolio.ledger import PortfolioLedger
from portfolio.quotes import Quote
from portfolio.types import OrderRequest

START = datetime(2026, 11, 25, 15, 0, tzinfo=UTC)
FX = Decimal(7)


class Quotes:
    current = None

    def update(self, when, *, bid=99.95, ask=100, size=10, ticker="SPY", source="alpaca_ws"):
        self.current = Quote(ticker, when, bid, ask, source, "iex", True, 1, when, size, size, ("R",))

    def fillable(self, ticker, now, max_age):
        quote = self.current
        return quote if quote and quote.ticker == ticker and quote.fillable(now, max_age) else None


@pytest.fixture
def account(tmp_path):
    ledger = PortfolioLedger(tmp_path / "execution.sqlite3")
    ledger.open_account("A", FX, START - timedelta(hours=8))
    yield ledger
    ledger.close()


def order(at=START, **kwargs):
    values = {
        "order_id": "o-1",
        "account_id": "A",
        "symbol": "SPY",
        "quantity": Decimal(5),
        "order_type": "market",
        "submitted_at": at,
        "price_hint": Decimal(100),
        "sector": "index",
        "strategy_version": "v1",
        "event_id": "e-1",
    }
    return OrderRequest(**(values | kwargs))


async def test_shadow_uses_post_latency_realtime_quotes_and_persists_partial_liquidity(account):
    quotes = Quotes()
    quotes.update(START, size=2)
    broker = ShadowBroker(slippage_bps=Decimal(1))
    engine = PortfolioEngine(account, quotes, broker)

    await engine.submit(order(), START, FX)
    before = START + timedelta(milliseconds=100)
    quotes.update(before, size=2)
    assert (await engine.tick(before, FX))["shadow_fills"] == 0
    first = START + timedelta(milliseconds=600)
    quotes.update(first, size=2)
    assert (await engine.tick(first, FX))["shadow_fills"] == 1
    assert account.order("o-1").status == "partially_filled"
    assert account.fills("A")[0].price == Decimal("100.01")
    assert account.fills("A")[0].quantity == 2

    resumed = PortfolioEngine(account, quotes, broker)
    assert (await resumed.tick(first + timedelta(milliseconds=100), FX))["shadow_fills"] == 0
    second = START + timedelta(seconds=1)
    quotes.update(second)
    await resumed.tick(second, FX)
    assert account.order("o-1").status == "filled"
    assert account.positions("A")[0].quantity == 5
    assert len(account.net_worth_history("A")) == 1


async def test_shadow_fails_closed_on_delayed_quotes_and_extended_market_orders(account):
    quotes = Quotes()
    engine = PortfolioEngine(account, quotes, ShadowBroker())
    quotes.update(START, source="alpaca_rest")
    with pytest.raises(ExecutionRejected, match="realtime_quote_unavailable"):
        await engine.submit(order(), START, FX)

    extended = datetime(2026, 11, 25, 13, tzinfo=UTC)
    quotes.update(extended)
    with pytest.raises(ExecutionRejected, match="extended_hours_requires_day_limit"):
        await engine.submit(order(extended, extended_hours=True), extended, FX)
    await engine.submit(
        order(extended, extended_hours=True, order_type="limit", limit_price=Decimal(100)), extended, FX
    )
    later = extended + timedelta(seconds=1)
    quotes.update(later, ask=101)
    assert (await engine.tick(later, FX))["shadow_fills"] == 0


async def test_limit_controls_protection_and_queued_flatten(account):
    quotes = Quotes()
    engine = PortfolioEngine(account, quotes, ShadowBroker(), risk=RiskLimits(max_symbol=Decimal("0.5")))
    quotes.update(START)
    with pytest.raises(ExecutionRejected, match="single_symbol_limit"):
        await engine.submit(order(quantity=Decimal(8)), START, FX)
    await engine.submit(order(stop_loss_pct=Decimal(3)), START, FX)
    first = START + timedelta(seconds=1)
    quotes.update(first)
    await engine.tick(first, FX)
    assert account.positions("A")[0].quantity == 5
    dipped = first + timedelta(seconds=1)
    quotes.update(dipped, bid=95.9, ask=96)
    await engine.tick(dipped, FX)
    assert [item.reason for item in account.orders("A", {"pending"})] == ["protective_stop"]
    await engine.flatten(dipped)
    stale = dipped + timedelta(minutes=1)
    assert (await engine.tick(stale, FX))["flatten_pending"]
    quotes.update(stale, bid=96.5, ask=96.6)
    assert (await engine.tick(stale, FX))["flatten_pending"]
    current = stale + timedelta(seconds=1)
    quotes.update(current, bid=96.6, ask=96.7)
    assert (await engine.tick(current, FX))["shadow_fills"] == 1
    assert not account.positions("A")
    assert not (await engine.tick(current + timedelta(seconds=1), FX))["flatten_pending"]


async def test_alpaca_mock_reconciles_cumulative_partial_fills_without_double_booking(account, monkeypatch):
    from alpaca.common.exceptions import APIError
    from alpaca.trading import client as alpaca_sdk

    submitted = []
    configured = []
    remote = None
    quotes = Quotes()

    def response(at, filled, price, status):
        return SimpleNamespace(
            id="remote-id",
            status=status,
            filled_qty=str(filled),
            filled_avg_price=str(price),
            updated_at=at,
            filled_at=None,
            submitted_at=at,
            created_at=at,
            replaced_by=None,
        )

    class Fake:
        def get_asset(self, symbol):
            return SimpleNamespace(
                tradable=True,
                marginable=True,
                shortable=True,
                easy_to_borrow=True,
                fractionable=True,
                asset_class="us_equity",
            )

        def get_account(self):
            return SimpleNamespace(
                status="ACTIVE",
                trading_blocked=False,
                account_blocked=False,
                buying_power="10000",
                shorting_enabled=True,
            )

        def get_order_by_client_id(self, client_id):
            if remote is None:
                raise APIError("test fallback", SimpleNamespace(response=SimpleNamespace(status_code=404)))
            return remote

        def get_order_by_id(self, _):
            return remote

        def get_open_position(self, _):
            if remote is None:
                raise APIError("test fallback", SimpleNamespace(response=SimpleNamespace(status_code=404)))
            return SimpleNamespace(qty=remote.filled_qty, side="long")

        def submit_order(self, request):
            nonlocal remote
            submitted.append(request)
            remote = response(START + timedelta(seconds=1), 2, 100, "partially_filled")
            return remote

    def client(*args, **kwargs):
        configured.append(kwargs)
        return Fake()

    monkeypatch.setattr(alpaca_sdk, "TradingClient", client)
    broker = AlpacaPaperBroker("test-placeholder", "test-placeholder")
    assert configured == [{"paper": True, "url_override": PAPER_ENDPOINT}]
    engine = PortfolioEngine(account, quotes, broker)
    quotes.update(START)
    await engine.submit(order(), START, FX)
    one = START + timedelta(seconds=1)
    quotes.update(one)
    await engine.tick(one, FX)
    assert len(submitted) == 1 and submitted[0].client_order_id == account.order("o-1").external_client_id
    assert account.order("o-1").status == "partially_filled"

    resumed = PortfolioEngine(account, quotes, broker)
    two = START + timedelta(seconds=2)
    remote = response(two, 5, 101.2, "filled")
    quotes.update(two)
    await resumed.tick(two, FX)
    await resumed.tick(two + timedelta(seconds=1), FX)
    assert len(submitted) == 1
    assert [fill.price for fill in account.fills("A")] == [Decimal(100), Decimal(102)]
    assert account.order("o-1").status == "filled"


async def test_shadow_synthetic_forward_settles_pnl_and_expiry_without_stock_principal(account):
    quotes = Quotes()
    quotes.update(START, bid=100, ask=100)
    engine = PortfolioEngine(account, quotes, ShadowBroker(slippage_bps=Decimal(0)))
    await engine.submit(
        order(
            quantity=Decimal("-4.5"),
            instrument_type="synthetic_forward",
            hold_until=START + timedelta(seconds=3),
        ),
        START,
        FX,
    )
    fill_at = START + timedelta(seconds=1)
    quotes.update(fill_at, bid=100, ask=100)
    await engine.tick(fill_at, FX)
    assert account.account("A").cash_usd == account.account("A").initial_usd
    assert account.positions("A")[0].quantity == Decimal("-4.5")

    due = START + timedelta(seconds=3)
    quotes.update(due, bid=90, ask=90)
    await engine.tick(due, FX)
    assert [row.reason for row in account.orders("A", {"pending"})] == ["holding_horizon_expired"]
    filled = due + timedelta(seconds=1)
    quotes.update(filled, bid=90, ask=90)
    await engine.tick(filled, FX)
    assert account.positions("A") == []
    assert account.account("A").cash_usd == account.account("A").initial_usd + 45


async def test_actual_early_close_stages_and_partial_overnight_reduction(account):
    close = datetime(2026, 11, 27, 18, tzinfo=UTC)
    before = close - timedelta(hours=1)
    seed = order(before, quantity=Decimal(40))
    account.reserve_order(seed)
    account.apply_fill(seed.order_id, "entry-fixture", seed.quantity, Decimal(100), before)
    pending = order(before, order_id="pending-fixture", symbol="QQQ", quantity=Decimal(2))
    account.reserve_order(pending, prices={"SPY": Decimal(100)})

    quotes = Quotes()
    engine = PortfolioEngine(
        account,
        quotes,
        ShadowBroker(slippage_bps=Decimal(0)),
        risk=RiskLimits(intraday_leverage=Decimal(25), overnight_leverage=Decimal(10)),
    )
    assert (engine.risk.intraday_leverage, engine.risk.overnight_leverage) == (4, 2)
    assessment = close - timedelta(minutes=30)
    quotes.update(assessment, bid=100, ask=100, size=50)
    report = await engine.tick(assessment, FX)
    assert report["risk"]["A"]["phase"] == "assessment"
    assert report["risk"]["A"]["overnight_margin_shortfall_usd"] > 0
    assert account.order(pending.order_id).status == "pending"

    restrict = close - timedelta(minutes=15)
    quotes.update(restrict, bid=100, ask=100, size=50)
    report = await engine.tick(restrict, FX)
    assert report["risk"]["A"]["phase"] == "restrict"
    assert account.order(pending.order_id).status == "canceled"
    assert account.positions("A")[0].quantity == 40
    assert not account.orders("A", {"pending"})

    reduce = close - timedelta(minutes=5)
    quotes.update(reduce, bid=100, ask=100, size=50)
    await engine.tick(reduce, FX)
    forced = account.orders("A", {"pending"})[0]
    assert forced.quantity == -12 and forced.reduce_only
    updated = reduce + timedelta(seconds=1)
    quotes.update(updated, bid=100, ask=100, size=50)
    await engine.tick(updated, FX)
    assert account.positions("A")[0].quantity == 28

    # At the close, the latest quote is unavailable. The engine reports risk without reusing it.
    closing = await engine.tick(close, FX)
    assert closing["risk"]["A"]["close_violation"] == "unverified_close_missing_quotes"
    assert closing["risk"]["A"]["missing_quotes"] == ["SPY"]
    assert len(account.fills("A")) == 2
    assert account.fills("A", limit=1)[0].quantity == -12
    await engine.tick(close + timedelta(seconds=1), FX)
    warnings = [row for row in account.journal("A") if row.category == "risk_event"]
    assert len(warnings) == 1 and warnings[0].cash_delta_usd == 0
    assert warnings[0].details["reason"] == "unverified_close_missing_quotes"


async def test_symbol_initial_margin_and_spread_are_stricter_than_gross_leverage(account):
    class Assets:
        async def get(self, _):
            return SimpleNamespace(tradable=True, marginable=True, fractionable=True, asset_class="us_equity")

    quotes = Quotes()
    risk = RiskLimits(
        max_symbol=Decimal(4),
        max_sector=Decimal(4),
        symbol_initial_margin={"SPY": Decimal("0.9")},
        max_spread_fraction=Decimal("0.02"),
    )
    engine = PortfolioEngine(account, quotes, ShadowBroker(assets=Assets()), risk=risk)
    quotes.update(START, bid=95, ask=100)
    with pytest.raises(ExecutionRejected, match="spread_circuit"):
        await engine.submit(order(quantity=Decimal(18)), START, FX)
    quotes.update(START, bid=99, ask=100)
    with pytest.raises(ExecutionRejected, match="symbol_initial_margin"):
        await engine.submit(order(quantity=Decimal(18)), START, FX)


async def test_configured_trailing_stop_reuses_favorable_mark_after_restart(account):
    quotes = Quotes()
    broker = ShadowBroker(slippage_bps=Decimal(0))
    risk = RiskLimits(trailing_stop_fraction=Decimal(".05"))
    engine = PortfolioEngine(account, quotes, broker, risk=risk)
    quotes.update(START, bid=100, ask=100)
    await engine.submit(order(), START, FX)
    opened = START + timedelta(seconds=1)
    quotes.update(opened, bid=100, ask=100)
    await engine.tick(opened, FX)
    top = opened + timedelta(seconds=1)
    quotes.update(top, bid=115, ask=115)
    await engine.tick(top, FX)

    restarted_ledger = PortfolioLedger(account.path)
    try:
        reloaded = PortfolioEngine(restarted_ledger, quotes, broker, risk=risk)
        reversal = top + timedelta(seconds=1)
        quotes.update(reversal, bid=108, ask=108)
        await reloaded.tick(reversal, FX)
        assert [row.reason for row in restarted_ledger.orders("A", {"pending"})] == ["trailing_stop"]
    finally:
        restarted_ledger.close()


async def test_market_circuit_requires_realtime_benchmark_window(account):
    quotes = Quotes()
    quotes.update(START, bid=100, ask=100)
    engine = PortfolioEngine(
        account, quotes, ShadowBroker(), risk=RiskLimits(benchmark_circuit_fraction=Decimal(".05"))
    )
    await engine.tick(START, FX)
    with pytest.raises(ExecutionRejected, match="benchmark_circuit_unready"):
        await engine.submit(order(), START, FX)
    current = START + timedelta(minutes=1)
    quotes.update(current, bid=94, ask=94)
    result = await engine.tick(current, FX)
    assert result["risk"]["A"]["benchmark_guard"] == "benchmark_circuit"
    with pytest.raises(ExecutionRejected, match="^benchmark_circuit$"):
        await engine.submit(order(current), current, FX)
    assert not account.orders("A")


async def test_opening_gap_uses_last_complete_prior_close_mark(account):
    friday = datetime(2026, 11, 27, 17, 59, tzinfo=UTC)
    seed = order(friday, quantity=Decimal(5))
    account.reserve_order(seed)
    account.apply_fill(seed.order_id, "fixture-gap", seed.quantity, Decimal(100), friday)
    baseline = account.mark("A", {"SPY": Decimal(100)}, FX, friday)
    monday = datetime(2026, 11, 30, 14, 30, tzinfo=UTC)
    quotes = Quotes()
    quotes.update(monday, bid=90, ask=90)
    engine = PortfolioEngine(account, quotes, ShadowBroker())
    report = await engine.tick(monday, FX)
    assert (
        report["risk"]["A"]["opening_gap_usd_return"] == (baseline.equity_usd - 50) / baseline.equity_usd - 1
    )
