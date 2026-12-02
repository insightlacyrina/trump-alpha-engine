from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger
from portfolio.review import write_private_review
from quant.calendar import SessionClock


async def test_close_report_reads_accounting_but_only_uses_local_model(tmp_path):
    close = datetime(2026, 11, 27, 18, tzinfo=UTC)  # NYSE early close
    start = close - timedelta(hours=13)
    clock = SessionClock()
    ledger = PortfolioLedger(tmp_path / "portfolio.sqlite3")
    journal = DecisionJournal(tmp_path / "portfolio_events.sqlite3")
    prior = clock.previous_close(close)
    ledger.open_account("A:base", Decimal(7), prior - timedelta(days=2))
    ledger.mark("A:base", {}, Decimal(7), prior)
    ledger.record_charge("A:base", "charge", Decimal(10), close - timedelta(hours=1), category="commissions_usd")
    ledger.mark("A:base", {}, Decimal(7), close)
    ledger.mark("A:base", {}, Decimal(99), close + timedelta(minutes=1))
    portfolio = SimpleNamespace(clock=clock, ledger=ledger, journal=journal, version="base")

    class LocalRules:
        async def run(self, key, prompt, local, fallback, **options):
            assert options["admitted"] is False and prompt == ""
            assert "A:base" not in local and "9930" not in local
            return SimpleNamespace(output=fallback, backend="local_rules", metadata=dict)

    output = tmp_path / "private_reviews" / "report.json"
    try:
        await write_private_review(output, portfolio, LocalRules(), start, close, historical={}, quality={})
        import json

        report = json.loads(output.read_text())
        row = report["accounting"]["accounts"][0]
        assert Decimal(row["nav_change_cny"]).quantize(Decimal(".01")) == -70 and Decimal(row["commission_usd"]) == 10
        assert row["accounting_attribution"] and report["backend"] == "local_rules"
        assert report["accounting"]["prediction_error"] is None
        assert output.stat().st_mode & 0o077 == 0
    finally:
        journal.close()
        ledger.close()
