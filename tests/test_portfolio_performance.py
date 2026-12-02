import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from portfolio.ledger import PortfolioLedger
from portfolio.performance import benchmark_metrics, statistics
from portfolio.types import OrderRequest
from quant.calendar import SessionClock

D = Decimal


def _stamp(value):
    return value.isoformat(timespec="microseconds")


def test_v5_migration_and_three_year_performance_preserve_early_peak_and_gaps(tmp_path):
    path = tmp_path / "performance.sqlite3"
    clock = SessionClock().calendar
    sessions = clock.sessions_in_range("2022-01-03", "2025-01-03")
    closes = [clock.session_close(label).to_pydatetime() for label in sessions]
    opened = closes[0] - timedelta(hours=1)
    old = PortfolioLedger(path)
    try:
        old.open_account("A", D(8), opened)
        mark = old.mark("A", {}, D(8), opened)
        raw = json.loads(json.dumps(asdict(mark), default=str))
    finally:
        old.close()

    expected_marks = 44 * (len(closes) - 1)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE performance_days")
        db.execute("PRAGMA user_version=5")
        db.execute("DELETE FROM marks")

        def rows():
            for day, close in enumerate(closes):
                if day == 50:
                    continue
                for minute in range(44):
                    at = close - timedelta(minutes=43 - minute)
                    cny, usd = D(10000), D(1250)
                    if day == 1 and minute == 2:
                        cny, usd = D(15000), D(1700)
                    elif day == 1 and minute == 5:
                        cny, usd = D(7500), D(850)
                    elif day == len(closes) - 1:
                        cny, usd = D(12500), D(1600)
                    key = f"sample-{day}-{minute}"
                    content = {
                        **raw,
                        "mark_id": key,
                        "at": _stamp(at),
                        "equity_cny": str(cny),
                        "equity_usd": str(usd),
                        "gross_exposure_usd": str(usd * 3 if day == 1 and minute == 3 else 0),
                    }
                    yield "A", key, _stamp(at), json.dumps(content), "{}"

        db.executemany("INSERT INTO marks VALUES (?,?,?,?,?)", rows())
        assert db.execute("SELECT count(*) FROM marks").fetchone()[0] == expected_marks > 30_000

    first = PortfolioLedger(path)
    try:
        days = first.performance_days("A")
        assert sum(day.points for day in days) == expected_marks
        assert days[1].cny_max == D(15000)
        assert days[1].cny_min == D(7500)
        report = statistics(
            first.net_worth_history("A", limit=480),
            [],
            D(1250),
            initial_cny=D(10000),
            days=days,
            opened_at=opened,
        )
        assert report["first_mark_at"] < closes[0]
        assert report["as_of"] == closes[-1]
        assert report["nav_cny"] == D(12500) and report["nav_usd"] == D(1600)
        assert report["max_drawdown"] == D(".5")
        assert report["max_drawdown_usd"] == D(".5")
        assert report["peak_leverage"] == D(3)
        assert report["currency_metrics"]["USD"]["annualization_status"] == "available"
        assert report["currency_metrics"]["USD"]["daily_returns"] == len(closes) - 3
        assert report["currency_metrics"]["USD"]["missing_day_pairs"] == 2
        assert report["currency_metrics"]["CNY"]["cagr"] > 0
        assert report["curve"][0]["at"] == report["first_mark_at"]
        assert report["curve"][-1]["at"] == report["as_of"]
        assert min(row["drawdown"] for row in report["curve"]) == -D(".5")
        assert len(report["curve"]) <= 480
        assert len(first.net_worth_history("A", limit=480)) == 480
        first.rebuild_performance("A")
        assert first.performance_days("A") == days
    finally:
        first.close()

    restored = PortfolioLedger(path)
    try:
        assert restored.performance_days("A") == days
    finally:
        restored.close()


def test_early_close_not_mistaken_for_late_mark_and_gap_blocks_daily_pairs():
    ledger = PortfolioLedger()
    try:
        wed = datetime(2026, 11, 25, 21, tzinfo=UTC)
        early_close = datetime(2026, 11, 27, 18, tzinfo=UTC)
        monday = datetime(2026, 11, 30, 21, tzinfo=UTC)
        tuesday = datetime(2026, 12, 1, 21, tzinfo=UTC)
        ledger.open_account("A", D(8), wed - timedelta(hours=3))
        ledger.mark("A", {}, D(8), wed)
        ledger.mark("A", {}, D(9), early_close - timedelta(minutes=4))
        ledger.mark("A", {}, D(20), early_close + timedelta(hours=2))
        ledger.mark("A", {}, D(10), monday - timedelta(hours=4))
        ledger.mark("A", {}, D(12), tuesday)
        all_marks = ledger.net_worth_history("A")
        report = statistics(all_marks, [], D(1250), initial_cny=D(10000))
        assert report["daily_cny"] == {"2026-11-25": D(10000), "2026-11-27": D(11250), "2026-12-01": D(15000)}
        assert report["today_return"] is None  # Monday's close is missing entirely.
        assert report["currency_metrics"]["CNY"]["daily_returns"] == 1
        assert report["currency_metrics"]["CNY"]["missing_day_pairs"] == 2
        assert benchmark_metrics(report["daily_cny"], report["daily_cny"])["count"] == 1
        incremental = statistics([], [], D(1250), initial_cny=D(10000), days=ledger.performance_days("A"))
        assert incremental["currency_metrics"] == report["currency_metrics"]
    finally:
        ledger.close()


def test_converted_cash_is_counted_in_usd_nav_without_changing_collateral():
    ledger = PortfolioLedger()
    try:
        now = datetime(2026, 11, 25, 20, 58, tzinfo=UTC)
        ledger.open_account("A", D(8), now)
        ledger.mark("A", {}, D(8), now, "opening")
        move = now + timedelta(minutes=1)
        ledger.convert_currency("A", "conversion", "USD", D(1000), D(8), move)
        mark = ledger.mark("A", {}, D(8), move)
        report = statistics([], [], D(1250), initial_cny=D(10000), days=ledger.performance_days("A"))
        assert mark.equity_usd == D(250) and report["nav_usd"] == D(1250)
        assert report["return_usd"] == report["return_cny"] == 0
        assert report["max_drawdown_usd"] == 0
    finally:
        ledger.close()


def test_out_of_order_and_replaced_marks_rebuild_only_affected_date_and_preserve_negative_nav():
    ledger = PortfolioLedger()
    try:
        now = datetime(2026, 11, 25, 19, tzinfo=UTC)
        ledger.open_account("A", D(8), now)
        ledger.mark("A", {}, D(8), now)
        ledger.mark("A", {}, D(12), now + timedelta(minutes=10), "later")
        ledger.mark("A", {}, D(4), now + timedelta(minutes=5), "historical")
        day = ledger.performance_days("A")[0]
        assert day.points == 3 and day.cny_min == D(5000)
        assert day.cny_drawdown == D(".5")
        ledger.mark("A", {}, D(24), now + timedelta(seconds=30))
        day = ledger.performance_days("A")[0]
        assert day.points == 3 and day.cny_max == D(30000)

        entry_at = now + timedelta(minutes=15)
        order = OrderRequest("borrowed", "A", "SPY", D(40), "market", entry_at, D(100))
        ledger.reserve_order(order)
        ledger.apply_fill(order.id, "fill", D(40), D(100), entry_at)
        mark = ledger.mark("A", {"SPY": D(35)}, D(8), entry_at + timedelta(minutes=1))
        assert mark.equity_usd == D(-1350)
        report = statistics([], [], D(1250), initial_cny=D(10000), days=ledger.performance_days("A"))
        assert report["nav_cny"] == D(-10800) and report["nav_usd"] == D(-1350)
        assert report["max_drawdown"] > 1 and report["max_drawdown_usd"] > 1
        assert report["currency_metrics"]["CNY"]["annualization_status"] == "nonpositive_equity"
        assert report["currency_metrics"]["CNY"]["cagr"] is None
    finally:
        ledger.close()
