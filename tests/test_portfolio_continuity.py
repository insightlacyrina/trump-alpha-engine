from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import SecretStr, ValidationError

from app.portfolio_runtime import persistent_books, version_for
from common.config import Settings
from portfolio.engine import PortfolioEngine, RiskLimits
from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger
from portfolio.service import PortfolioService, risk_from_settings, scenarios

DEFAULT_BOOKS = {"A", "M2", "DA", "L", "CS", "B", "C", "D", "E", "MKT2", "F", "I", "S0", "S10"}


def test_new_controls_and_optional_books_preserve_existing_book_version(tmp_path):
    model = tmp_path / "continuity-model.gguf"
    model.write_bytes(b"model metadata fixture")
    base = Settings.model_construct(llama_model=model)
    extended = base.model_copy(update={
        "portfolio_risk_warning_drawdown": Decimal(".15"),
        "portfolio_recovery_max_gross": Decimal(".20"),
        "portfolio_recovery_loss_limit": Decimal(".03"),
        "portfolio_risk_approval_token": SecretStr("local-fixture-approval"),
        "portfolio_surprise_enabled": True,
        "portfolio_surprise_exploration_enabled": True,
        "portfolio_adaptive_fixed_enabled": True,
        "portfolio_cash_cny_enabled": True,
    })

    assert version_for(base) == version_for(extended)
    assert {row.code for row in scenarios(base)} == DEFAULT_BOOKS
    assert {row.code for row in scenarios(extended)} == DEFAULT_BOOKS | {"SU", "SE", "DF", "FC"}
    assert version_for(base.model_copy(update={"portfolio_strategy_version": "v03"})) != version_for(base)

    def activate(settings, ledger, journal, time, rate):
        version = version_for(settings)
        bindings = persistent_books(ledger, journal, settings, version)
        service = PortfolioService(settings, ledger, journal, None, None, {}, version=version, account_bindings=bindings)
        service.fx = SimpleNamespace(rate=Decimal(rate), source_url="https://fixture.example/fx", timestamp=time)
        service.activate(time)
        return {account.account_id: account for account in ledger.accounts()}

    ledger = PortfolioLedger(tmp_path / "portfolio.sqlite3")
    journal = DecisionJournal(tmp_path / "portfolio_events.sqlite3")
    try:
        before = activate(base, ledger, journal, datetime(2026, 1, 5, tzinfo=UTC), "7.1")
        after = activate(extended, ledger, journal, datetime(2026, 1, 6, tzinfo=UTC), "7.2")
        assert len(before) == 14 and len(after) == 18
        assert {key: after[key] for key in before} == before
        assert after[f"FC:{version_for(base)}"].cash_cny == Decimal(10000)
        revised = extended.model_copy(update={"portfolio_strategy_version": "v03"})
        assert activate(revised, ledger, journal, datetime(2026, 1, 7, tzinfo=UTC), "7.3") == after
    finally:
        journal.close()
        ledger.close()


def test_nominal_hard_gross_caps_and_market_session_boundaries():
    settings = Settings.model_construct()
    risk = risk_from_settings(settings)
    assert (risk.intraday_leverage, risk.overnight_leverage) == (Decimal(4), Decimal(2))
    with pytest.raises(ValidationError):
        Settings(_env_file=None, portfolio_intraday_leverage=5, portfolio_overnight_leverage=3)
    hard_capped = RiskLimits(intraday_leverage=Decimal(5), overnight_leverage=Decimal(3))
    engine = PortfolioEngine(None, None, None, risk=hard_capped)

    def at(year, month, day, hour, minute=0):
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    assert engine._leverage(at(2025, 11, 28, 16)) == Decimal(4)
    assert engine._leverage(at(2025, 11, 28, 17, 45)) == Decimal(2)
    assert engine._leverage(at(2025, 11, 28, 18)) == Decimal(2)
    assert engine._leverage(at(2025, 11, 28, 13)) == Decimal(2)
    assert engine._leverage(at(2025, 11, 27, 16)) == Decimal(2)
    assert engine._leverage(at(2025, 11, 29, 16)) == Decimal(2)


async def test_daily_spy_rebalances_as_separate_early_close_aware_book(tmp_path):
    from datetime import timedelta

    from portfolio.fx import FXRate
    from portfolio.replay import Fixture, RecordedAssets, RecordedFeed, ReplaySettings

    early = datetime(2025, 11, 28, 17, 30, tzinfo=UTC)
    assets = RecordedAssets(fixture=True)
    feed = RecordedFeed()
    settings = ReplaySettings(data_dir=tmp_path, portfolio_daily_levered_spy_enabled=True)
    fx = FXRate(early - timedelta(days=1), Decimal(7), "https://example.org/fx", "fixture",
                early.date() - timedelta(days=1), early - timedelta(hours=20))
    service = Fixture(tmp_path, settings, feed, fx, assets).start()
    try:
        for current in (early - timedelta(seconds=1), early, early + timedelta(seconds=1)):
            feed.tick(current, size=100)
            await service.step(current)
        assert len(service.ledger.fills("MKT2:fixture")) == 1
        assert len(service.ledger.fills("MKT2D:fixture")) == 1
        monday = datetime(2025, 12, 1, 20, 30, tzinfo=UTC)
        for current in (monday, monday + timedelta(seconds=1)):
            feed.tick(current, shift=100, size=100)
            await service.step(current)
        assert len(service.ledger.fills("MKT2:fixture")) == 1
        assert len(service.ledger.fills("MKT2D:fixture")) == 2
    finally:
        service.journal.close()
        service.ledger.close()
