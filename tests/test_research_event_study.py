from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from research.event_study import ClusterObservation, StudyBar, bh_fdr, clustered_mean, event_study

START = datetime(2026, 11, 25, 14, 30, tzinfo=UTC)
GRID = tuple(START + timedelta(minutes=5 * i) for i in range(10))
EVENT = GRID[7] - timedelta(seconds=35)
AS_OF = GRID[-1] + timedelta(minutes=5)
MARKET = (0, 0.003, -0.004, 0.001, 0.006, -0.002, 0.005, 0.01, -0.02, 0.004)
SECTOR = (0, -0.005, -0.001, 0.005, -0.004, 0.007, 0.001, 0.004, -0.01, 0.003)


def bars_for(ticker, returns):
    price = 100.0
    rows = []
    for at, change in zip(GRID, returns, strict=True):
        price *= 1 + change
        rows.append(StudyBar(ticker, at, at + timedelta(seconds=1), price))
    return rows


def wave():
    target = [0, *[0.001 + 2 * value for value in MARKET[1:7]], 0.031, -0.045, 0.009]
    return bars_for("XOM", target) + bars_for("SPY", MARKET) + bars_for("XLE", SECTOR)


def measure(bars, **kwargs):
    return event_study(
        bars,
        symbol="XOM",
        event_at=EVENT,
        as_of=kwargs.pop("as_of", AS_OF),
        window=kwargs.pop("window", (0, 1)),
        estimation=(-6, -1),
        min_observations=4,
        **kwargs,
    )


def test_adjustments_market_model_and_car_bhar_are_distinct():
    report = measure(wave(), sector="XLE")
    assert report.baseline_at == GRID[6]
    assert set(report.methods) == {"market_adjusted", "sector_adjusted", "market_model", "ridge"}
    ordinary = report.methods["market_adjusted"]
    assert ordinary.complete
    assert [row.relative_bar for row in ordinary.points] == [0, 1]
    assert ordinary.points[0].timestamp == GRID[7]
    assert ordinary.car == pytest.approx((0.031 - 0.01) + (-0.045 + 0.02))
    assert ordinary.bhar == pytest.approx(1.031 * 0.955 - 1.01 * 0.98)
    sector = report.methods["sector_adjusted"]
    assert sector.car == pytest.approx((0.031 - 0.004) + (-0.045 + 0.01))
    ols = report.methods["market_model"]
    assert ols.fit.intercept == pytest.approx(0.001)
    assert ols.fit.betas["SPY"] == pytest.approx(2.0)
    assert ols.fit.trained_through == GRID[6]
    assert ols.car == pytest.approx(0.004)
    assert ols.bhar == pytest.approx(1.031 * 0.955 - 1.021 * 0.961)


def test_pre_event_vintage_frozen_and_incomplete_horizon_never_aggregated():
    bars = wave()
    revised = replace(bars[3], available_at=AS_OF, close=999)
    post = replace(bars[8], available_at=AS_OF + timedelta(minutes=1), close=999)
    initial = measure(bars)
    altered = measure([*bars, revised, post])
    assert altered.methods["market_model"].fit == initial.methods["market_model"].fit
    assert altered.methods["market_model"].car == initial.methods["market_model"].car

    short = measure([*bars, revised, post], as_of=GRID[8], timeline=GRID)
    outcome = short.methods["market_adjusted"]
    assert outcome.points[0].abnormal_return is not None
    assert outcome.points[1].timestamp == GRID[8]
    assert outcome.points[1].target_return is None
    assert not outcome.complete
    assert outcome.car is None and outcome.bhar is None
    assert outcome.reason == "unavailable_event_window"


def test_missing_interior_bar_preserves_requested_periods():
    bars = [b for b in wave() if b.symbol != "XOM" or b.timestamp != GRID[8]]
    result = measure(bars, timeline=GRID, window=(-1, 2)).methods["market_adjusted"]
    assert [point.timestamp for point in result.points] == list(GRID[6:])
    assert result.points[0].target_return == pytest.approx(0.011)
    assert result.points[2].target_return is None and result.points[3].target_return is None
    assert result.car is None


def test_ridge_uses_only_past_and_recovers_small_multifactor_loadings():
    response = [0, *[0.001 + 1.5 * a - 0.75 * b for a, b in zip(MARKET[1:], SECTOR[1:], strict=True)]]
    rows = bars_for("XOM", response) + bars_for("SPY", MARKET) + bars_for("XLE", SECTOR)
    fit = measure(rows, factors=["XLE"], ridge_penalty=1e-8).methods["ridge"]
    assert fit.complete
    assert fit.fit.observations == 6
    assert fit.fit.betas == pytest.approx({"SPY": 1.5, "XLE": -0.75}, abs=1e-5)
    assert fit.fit.intercept == pytest.approx(0.001, abs=1e-6)
    assert fit.car == pytest.approx(0, abs=1e-6)


def test_late_historical_fits_rejected_and_availability_required():
    history = [replace(bar, available_at=GRID[-1]) if bar.timestamp < EVENT else bar for bar in wave()]
    report = measure(history, timeline=GRID)
    assert report.methods["market_model"].reason == "insufficient_pre_event_fit"
    assert report.methods["market_adjusted"].car is None
    with pytest.raises(ValueError, match="timezone-aware"):
        StudyBar("XOM", GRID[0].replace(tzinfo=None), AS_OF, 10)
    with pytest.raises(ValueError, match="availability"):
        StudyBar("XOM", GRID[0], GRID[0] - timedelta(seconds=1), 10)


def test_cluster_bootstrap_uses_cluster_sizes_and_seed():
    sample = [ClusterObservation("A", number) for number in (0.10, 0.20, 0.30)] + [
        ClusterObservation("B", -0.10)
    ]
    first = clustered_mean(sample, seed=123, resamples=199)
    second = clustered_mean(reversed(sample), seed=123, resamples=199)
    assert first == second
    assert first.mean == pytest.approx(0.125)
    assert (first.observations, first.clusters) == (4, 2)
    assert first.effective_clusters == pytest.approx(1.6)
    assert first.standard_error == pytest.approx(0.1125)
    assert first.confidence_low <= first.mean <= first.confidence_high
    assert 0 < first.p_value <= 1
    single = clustered_mean(sample[:3])
    assert single.effective_clusters == 1
    assert single.standard_error is None and single.p_value is None and single.resamples == 0


def test_bh_fdr_keeps_order_missing_p_values_and_ties():
    adjustment = bh_fdr([0.2, 0.04, None, 0.01, 0.04])
    assert adjustment[2] is None
    assert [q for q in adjustment if q is not None] == pytest.approx([0.2, 4 * 0.04 / 3, 0.04, 4 * 0.04 / 3])
    with pytest.raises(ValueError, match="p-values"):
        bh_fdr([0.05, float("nan")])
