from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.portfolio_runtime import persistent_books
from common.config import Settings
from portfolio.broker import BrokerUnavailable, BrokerUpdate, ShadowBroker
from portfolio.engine import ExecutionRejected, PortfolioEngine, RiskLimits
from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger
from portfolio.paper import PaperAccountBinding
from portfolio.quotes import Quote
from portfolio.service import PortfolioService
from portfolio.types import OrderRequest

D = Decimal
OPEN = datetime(2026, 11, 25, 15, tzinfo=UTC)


class Tape:
    def __init__(self):
        self.values = {}
        self.selected = ()

    async def set_symbols(self, symbols):
        self.selected = tuple(dict.fromkeys(symbols))[:30]
        return self.selected

    def tick(self, at, prices):
        for symbol, price in prices.items():
            self.values[symbol] = Quote(symbol, at, price, price + .01, "alpaca_ws", "iex", True,
                                        1, at, 100, 100, ("R",))

    def fillable(self, symbol, at, age):
        quote = self.values.get(symbol)
        return quote if quote and quote.fillable(at, age) else None


def request(key, account, symbol="SPY", quantity="5", at=OPEN, **values):
    return OrderRequest(key, account, symbol, D(quantity), "market", at, D(100), sector="test", **values)


async def test_drawdown_checks_pending_fill_and_submission_within_one_minute(tmp_path):
    ledger = PortfolioLedger(tmp_path / "ledger.sqlite3")
    tape = Tape()
    engine = PortfolioEngine(ledger, tape, ShadowBroker(), risk=RiskLimits(max_drawdown=D(".10")))
    ledger.open_account("A", D(8), OPEN - timedelta(hours=1))
    ledger.reserve_order(request("original", "A"))
    ledger.apply_fill("original", "first", D(5), D(100), OPEN)
    tape.tick(OPEN, {"SPY": 100, "QQQ": 100})
    await engine.tick(OPEN, D(8))
    await engine.submit(request("queued", "A", "QQQ", "1"), OPEN, D(8))

    # A peak is seen between minute marks and survives restart. The queued order
    # is checked directly on the matching path, without a preceding risk tick.
    peak, dip = OPEN + timedelta(seconds=1), OPEN + timedelta(seconds=2)
    tape.tick(peak, {"SPY": 115})
    await engine.tick(peak, D(8))
    ledger.close()
    ledger = PortfolioLedger(tmp_path / "ledger.sqlite3")
    engine = PortfolioEngine(ledger, tape, ShadowBroker(), risk=RiskLimits(max_drawdown=D(".10")))
    tape.tick(dip, {"SPY": 80, "QQQ": 100})
    assert not await engine._shadow(ledger.order("queued"), dip, D(8))
    assert ledger.order("queued").status_reason == "account_risk_halted"
    assert ledger.risk_state("A").state == "HALTED"
    with pytest.raises(ExecutionRejected, match="account_risk_halted"):
        await engine.submit(request("late", "A", "QQQ", "1", dip), dip, D(8))
    ledger.close()


async def test_archive_failures_and_missing_fx_preserve_exits_and_held_subscriptions():
    ledger, journal = PortfolioLedger(), DecisionJournal(":memory:")
    tape = Tape()
    first, held = "A:review", "B:review"
    for account in (first, held):
        ledger.open_account(account, D(8), OPEN - timedelta(hours=1))
    for index in range(30):
        symbol = "W" + chr(ord("A") + index // 26) + chr(ord("A") + index % 26)
        ledger.reserve_order(request(f"waiting-{index}", first, symbol, ".01"))
    ledger.reserve_order(request("original", held, "NUE", "1"))
    ledger.apply_fill("original", "first", D(1), D(100), OPEN)

    class BrokenArchive:
        def capture(self, _):
            raise OSError("test archive outage")

    async def broken_quotes(*_):
        raise OSError("test quote archive outage")

    engines = {code: PortfolioEngine(ledger, tape, ShadowBroker(), account_ids=(identity,))
               for code, identity in (("A", first), ("B", held))}
    service = PortfolioService(Settings.model_construct(), ledger, journal, tape, None, engines, version="review")
    service.archive = BrokenArchive()
    service.archive_quotes = broken_quotes
    service.control("flatten")
    first_tick = OPEN + timedelta(seconds=1)
    tape.tick(first_tick, {"NUE": 101})
    await service.step(first_tick)
    assert tape.selected[0] == "NUE"
    assert len(tape.selected) == 30
    assert not ledger.orders(first, {"pending"})
    assert service.health["execution_archive"] == service.health["quote_archive"] == "OSError"
    assert ledger.orders(held, {"pending"})[0].reduce_only

    next_quote = first_tick + timedelta(seconds=1)
    tape.tick(next_quote, {"NUE": 100})
    await service.step(next_quote)
    assert not ledger.positions(held)
    assert not ledger.net_worth_history(held)
    assert len(ledger.fills(held)) == 2
    journal.close()
    ledger.close()


async def test_reverse_split_rounds_executable_shares_and_settles_verified_cash_once():
    ledger, tape = PortfolioLedger(), Tape()
    ledger.open_account("A", D(8), OPEN - timedelta(hours=1))
    ledger.reserve_order(request("original", "A", quantity="4"))
    ledger.apply_fill("original", "first", D(4), D(20), OPEN)
    split = OPEN + timedelta(seconds=1)
    assert ledger.apply_split("A", "reverse", "SPY", D(1) / D(3), split, whole_shares_only=True)
    assert ledger.positions("A")[0].quantity == D(1)
    assert not ledger.journal("A", category="split_cash_in_lieu")
    engine = PortfolioEngine(ledger, tape, ShadowBroker(ideal=True))
    await engine.flatten(split)
    tape.tick(split, {"SPY": 59.9})
    await engine.tick(split, None)
    after = split + timedelta(seconds=1)
    tape.tick(after, {"SPY": 59.9})
    assert (await engine.tick(after, None))["shadow_fills"] == 1
    assert not ledger.positions("A")
    before = ledger.account("A").cash_usd
    for _ in range(2):
        assert not ledger.apply_split("A", "reverse", "SPY", D(1) / D(3), split,
                                      cash_in_lieu_price=D(60), cash_paid_at=after)
    assert abs(ledger.account("A").cash_usd - before - D(20)) < D("1e-22")
    assert len(ledger.journal("A", category="split_cash_in_lieu")) == 1
    ledger.close()


async def test_paper_disabled_still_cancels_legacy_and_preserves_bound_book():
    ledger, journal = PortfolioLedger(), DecisionJournal(":memory:")
    entry, legacy = "P:previous", "P:legacy"
    ledger.open_account(entry, D(8), OPEN - timedelta(hours=1), kind="paper")
    ledger.open_account(legacy, D(8), OPEN - timedelta(hours=2), kind="paper")
    ledger.reserve_order(request("legacy", legacy, external_client_id="owned"))
    ledger.update_order_broker("legacy", "remote-id", "new", OPEN)

    class Broker(ShadowBroker):
        remote = True
        observed = "same-paper-account"

        def __init__(self):
            super().__init__()
            self.canceled = []

        async def account_identity(self):
            return self.observed

        async def snapshot_inventory(self):
            return {}, set() if self.canceled else {"owned"}

        async def reconcile(self, order):
            return BrokerUpdate("remote-id", "new", D(0), None, OPEN)

        async def cancel(self, order):
            self.canceled.append(order.order_id)
            return BrokerUpdate("remote-id", "canceled", D(0), None, OPEN)

    broker = Broker()
    binding = PaperAccountBinding(broker, ledger, journal, {entry, legacy}, entry, allow_entries=False)
    engine = PortfolioEngine(ledger, Tape(), broker, account_ids={entry, legacy}, paper_binding=binding)
    report = await engine.tick(OPEN, None)
    assert report["paper_status"] == "alpaca_paper_drained"
    assert ledger.order("legacy").status == "canceled"
    assert journal.get("paper_broker_binding")["book"] == entry
    settings = Settings(_env_file=None, portfolio_paper_enabled=True, portfolio_paper_key="key", portfolio_paper_secret="secret")
    assert persistent_books(ledger, journal, settings, "new-version")["P"] == entry

    broker.observed = "other-account"
    restarted = PaperAccountBinding(broker, ledger, journal, {entry, legacy}, entry, allow_entries=True)
    with pytest.raises(BrokerUnavailable, match="account_binding_mismatch"):
        await restarted.ensure()
    assert broker.canceled == ["legacy"]
    ledger.close()
    journal.close()


async def test_buy_and_hold_completes_its_original_target_after_partial_expiry(tmp_path):
    from portfolio.fx import FXRate
    from portfolio.replay import Fixture, RecordedAssets, RecordedFeed, ReplaySettings

    feed = RecordedFeed()
    settings = ReplaySettings(data_dir=tmp_path)
    exchange = FXRate(OPEN - timedelta(days=1), D(8), "https://example.org/fx", "fixture", OPEN.date(), OPEN)
    service = Fixture(tmp_path, settings, feed, exchange, RecordedAssets(fixture=True)).start()
    try:
        for now, size in ((OPEN, 100), (OPEN + timedelta(seconds=1), 2),
                          (OPEN + timedelta(minutes=2), 100), (OPEN + timedelta(minutes=2, seconds=1), 100)):
            feed.tick(now, size=size)
            await service.step(now)
        initial, retry = service.ledger.orders("D:fixture")
        assert initial.status == "expired" and initial.filled_quantity == D(2)
        assert retry.status == "filled" and retry.quantity == initial.quantity - initial.filled_quantity
        assert service.ledger.positions("D:fixture")[0].quantity == initial.quantity
    finally:
        service.ledger.close()
        service.journal.close()
