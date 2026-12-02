import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from portfolio.portfolio_risk import ReturnObservation, estimate_risk, pit_observations
from research.pit import Availability, PointInTimeStore

START = datetime(2025, 1, 1, 21, tzinfo=UTC)
AS_OF = START + timedelta(days=77)


def observations():
    rng = random.Random(19)
    result = []
    for window in range(77):
        day = START + timedelta(days=window)
        market = rng.uniform(-0.02, 0.02)
        for name, value in (
            ("SPY", market),
            ("AAA", 2 * market + rng.uniform(-0.001, 0.001)),
            ("BBB", -0.5 * market + rng.uniform(-0.001, 0.001)),
        ):
            result.append(ReturnObservation(name, day, day + timedelta(minutes=1), value, "fixture", "v1"))
    return result


def test_pit_shrunk_covariance_beta_components_and_uncertainty_are_reproducible():
    rows = observations()
    weights = {"AAA": Decimal(".7"), "BBB": Decimal("-.3")}
    sectors = {"AAA": "Tech", "BBB": "Energy"}
    fit = estimate_risk(weights, rows, AS_OF, sectors=sectors)
    future = ReturnObservation(
        "AAA", rows[-2].period_end, AS_OF + timedelta(hours=1), -0.90, "fixture", "late"
    )
    assert fit == estimate_risk(weights, [future, *reversed(rows)], AS_OF, sectors=sectors)
    assert fit.status == "ready" and fit.risk_scale == 1
    assert fit.observations == 77 and 30 < fit.effective_samples < 77
    assert fit.symbol_hhi == pytest.approx(0.58) and fit.sector_hhi == pytest.approx(0.58)
    assert fit.beta["AAA"]["SPY"].estimate == pytest.approx(2, abs=0.025)
    assert fit.portfolio_beta["SPY"].estimate == pytest.approx(1.55, abs=0.025)
    assert fit.volatility.ci95[0] < fit.volatility.estimate < fit.volatility.ci95[1]
    assert sum(fit.component_volatility.values()) == pytest.approx(fit.volatility.estimate)
    assert fit.covariance["AAA"]["BBB"] == pytest.approx(fit.covariance["BBB"]["AAA"])
    assert len(fit.provenance["inputs_sha256"]) == 64
    later = estimate_risk(weights, [*rows, future], AS_OF + timedelta(hours=1), sectors=sectors)
    assert later.provenance["inputs_sha256"] != fit.provenance["inputs_sha256"]
    assert estimate_risk(weights, rows, AS_OF, target_volatility=Decimal(".05")).risk_scale < 1


def test_missing_or_stale_evidence_cannot_increase_risk():
    rows = observations()
    missing = estimate_risk({"AAA": 1, "NEW": 0.25}, rows, AS_OF, fallback_scale=Decimal(".4"))
    assert missing.status == "limited" and missing.risk_scale == Decimal(".4")
    assert missing.reasons == ("missing_history:NEW",)
    assert missing.volatility is None and not missing.covariance
    stale = estimate_risk({"AAA": 1}, rows, AS_OF + timedelta(days=20))
    assert stale.status == "limited" and stale.reasons == ("stale_synchronized_history",)
    assert stale.risk_scale < 1
    with pytest.raises(ValueError, match="Invalid risk estimation policy"):
        estimate_risk({"AAA": 1}, rows, AS_OF, fallback_scale=Decimal("1.1"))


def test_pit_adapter_uses_latest_available_revision_without_premature_visibility():
    with PointInTimeStore() as pit:
        version = pit.put_version(
            "risk.returns",
            "AAA:1",
            {"symbol": "AAA", "return": ".01"},
            Availability(START, START, START, "source", "old"),
            effective_at=START,
        )
        later = START + timedelta(hours=1)
        pit.put_version(
            "risk.returns",
            "AAA:1",
            {"symbol": "AAA", "return": ".02"},
            Availability(START, later, later, "source", "revised"),
            effective_at=START,
            supersedes=version.version_id,
        )
        assert pit_observations(pit, START)[0].value == 0.01
        assert pit_observations(pit, later)[0].value == 0.02
