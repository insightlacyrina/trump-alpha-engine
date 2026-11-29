import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from portfolio.archive import ExecutionArchive
from portfolio.decision import Decision
from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger
from portfolio.types import OrderRequest
from research.pit import PointInTimeStore

START = datetime(2025, 4, 4, 15, 30, tzinfo=UTC)


def tick(seconds):
    return START + timedelta(seconds=seconds)


def _decision():
    return Decision(
        id="decision-1",
        account_id="A",
        event_id="event-1",
        event_type="tariff",
        source_urls=["https://www.govinfo.gov/tariff?private=omitted"],
        published_at=tick(-10),
        first_seen_at=tick(-9),
        parsed_at=tick(-8),
        inferred_at=tick(-1),
        decided_at=START,
        symbol="SPY",
        action="open_long",
        leverage=Decimal(1),
        confidence=Decimal(".85"),
        catalyst_strength=Decimal(".5"),
        expected_horizon="1h",
        expected_return=None,
        invalidation_conditions=[],
        entry_conditions=[],
        exit_conditions=[],
        position_size=Decimal(1),
        decision_reason="Test known facts",
        strategy_version="strategy-v1",
        sector="index",
        stop_loss_pct=Decimal(3),
        price_hint=Decimal(100),
    )


def test_archive_separates_known_time_and_execution_and_deduplicates_restarts(tmp_path):
    ledger = PortfolioLedger(tmp_path / "ledger.sqlite3")
    journal = DecisionJournal(tmp_path / "proposals.sqlite3")
    pit = PointInTimeStore(tmp_path / "pit.duckdb")
    try:
        archive = ExecutionArchive(pit, ledger, journal)
        decision = _decision()
        journal.accept(decision.event_id, "{}", tick(-5))
        journal.prepare(decision)
        ledger.open_account("A", Decimal(8), tick(-20))
        ledger.reserve_order(
            OrderRequest(
                decision.id,
                "A",
                "SPY",
                Decimal(1),
                "market",
                tick(1),
                Decimal(100),
                event_id=decision.event_id,
                strategy_version=decision.strategy_version,
            )
        )
        first = archive.capture(tick(2))
        assert first == {"decisions": 1, "orders": 1, "fills": 0}
        decision_snapshot = pit.as_of("portfolio.decisions", decision.id, tick(2))
        assert decision_snapshot.availability.received_at == tick(-5)
        assert decision_snapshot.availability.source_url == "https://www.govinfo.gov/tariff"
        assert decision_snapshot.availability.signal_at == START
        assert pit.as_of("portfolio.decisions", decision.id, tick(1)) is None

        fill_id = "alpaca:test-order:1"
        ledger.apply_fill(
            decision.id, fill_id, Decimal(1), Decimal(100), tick(3), allow_late=True, received_at=tick(5)
        )
        key = json.dumps(["A", fill_id], separators=(",", ":"))
        assert archive.capture(tick(4)) == {"decisions": 0, "orders": 0, "fills": 0}
        assert pit.as_of("portfolio.orders", decision.id, tick(4)).payload["status"] == "pending"
        assert pit.as_of("portfolio.fills", key, tick(4)) is None
        assert archive.capture(tick(6)) == {"decisions": 0, "orders": 1, "fills": 1}
        fill = pit.as_of("portfolio.fills", key, tick(6))
        assert (fill.availability.fill_at, fill.availability.received_at, fill.available_at) == (
            tick(3),
            tick(5),
            tick(6),
        )
        assert fill.availability.data_source == "alpaca_paper_reconciliation"
        assert pit.as_of("portfolio.orders", decision.id, tick(6)).payload["status"] == "filled"
        assert ExecutionArchive(pit, ledger, journal).capture(tick(7)) == {
            "decisions": 0,
            "orders": 0,
            "fills": 0,
        }
    finally:
        pit.close()
        journal.close()
        ledger.close()
