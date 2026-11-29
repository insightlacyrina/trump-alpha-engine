from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from research.exposure import CARObservation, ExposurePath, ExposureResearch, estimate_exposure
from research.pit import Availability, PointInTimeStore
from research.surprise import (
    BookObservation,
    EmpiricalReturn,
    Evidence,
    ExecutionCosts,
    MarketContext,
    ReturnWindow,
    analyze_surprise,
    normalize_number,
)

EVENT = datetime(2026, 11, 26, 15, tzinfo=UTC)
NOW = EVENT + timedelta(minutes=5)
PRIOR = EVENT - timedelta(minutes=10)


def evidence(kind, value, at, metric="effective_tariff"):
    return Evidence(
        kind,
        metric,
        value,
        at,
        at,
        f"test {kind}",
        version="fixture-llm-v1" if kind == "llm_estimate" else None,
    )


def market():
    pre = ReturnWindow(EVENT - timedelta(minutes=30), PRIOR, PRIOR, 0.023, 0.004, "consolidated closes")
    reaction = ReturnWindow(PRIOR, NOW, NOW, 0.026, 0.002, "consolidated closes")
    gap = ReturnWindow(PRIOR, EVENT, NOW, 0.031, 0.01, "opening auction")
    book = BookObservation(NOW - timedelta(seconds=1), NOW, 100, 100.04, 40, 70, "IEX", True)
    return MarketContext(pre, reaction, gap, book, "long")


def test_surprise_computes_comparable_units_without_calling_model_output_observed():
    expected = evidence("llm_estimate", normalize_number("1,500 bp"), PRIOR)
    actual = evidence("observable", normalize_number("20%"), EVENT)
    scale = evidence("observable", normalize_number("2 pp"), PRIOR)
    report = analyze_surprise(
        event_at=EVENT, as_of=NOW, prior=expected, actual=actual, scale=scale, market=market()
    )
    assert report.difference.value == pytest.approx(0.05)
    assert report.standardized_surprise == pytest.approx(2.5)
    assert report.evidence_quality == "estimated"
    assert report.prior.version == "fixture-llm-v1"
    assert report.market.price_in == "elevated"
    assert set(report.market.flags) == {"PRICE_IN_RISK", "GAP_RISK"}
    assert report.market.liquidity == "ready"
    assert report.scores.catalyst == pytest.approx(2.5 / 3.5)
    assert report.scores.execution == pytest.approx(1 - report.market.spread_bps / 20)
    assert report.expected_net is None and report.scores.empirical_edge is None


def test_unknown_future_and_mismatched_unit_values_remain_unresolved():
    assert normalize_number("10–25%") is None
    assert normalize_number("25%", "bps") is None
    assert normalize_number(25) is None
    assert normalize_number(2.5, "USD million").value == 2_500_000
    expected = evidence("observable", normalize_number(15, "%"), PRIOR)
    actual = evidence("observable", normalize_number(15, "days"), EVENT)
    result = analyze_surprise(event_at=EVENT, as_of=NOW, prior=expected, actual=actual)
    assert result.difference is None and "policy_metric_or_unit_mismatch" in result.reasons
    delayed = replace(expected, available_at=EVENT)
    out_of_sample = replace(actual, available_at=NOW + timedelta(seconds=1))
    result = analyze_surprise(event_at=EVENT, as_of=NOW, prior=delayed, actual=out_of_sample)
    assert result.prior is None and result.actual is None
    assert result.evidence_quality == "unknown"
    assert result.scores.catalyst is None and result.expected_net is None


def test_liquidity_and_price_in_depend_on_pit_market_quality_and_side():
    context = market()
    assert context.quote is not None
    short = replace(context, direction="short", quote=replace(context.quote, timestamp=EVENT))
    result = analyze_surprise(event_at=EVENT, as_of=NOW, market=short)
    assert result.market.liquidity == "stale"
    assert result.market.price_in == "below_threshold"
    assert "STALE_QUOTE" in result.market.flags
    assert "PRICE_IN_RISK" not in result.market.flags
    assert result.scores.execution == 0
    future = replace(context, quote=replace(context.quote, available_at=NOW + timedelta(seconds=1)))
    result = analyze_surprise(event_at=EVENT, as_of=NOW, market=future)
    assert result.market.quote is None and result.market.liquidity == "unavailable"


def test_net_expected_return_requires_matured_matched_realized_returns_and_all_costs():
    estimate = EmpiricalReturn(
        "matched_realized_returns",
        PRIOR,
        0.015,
        6,
        20,
        "prior walk-forward records",
        "1d",
        "normal",
        "long",
        -0.01,
        0.025,
    )
    costs = ExecutionCosts(
        NOW, "observed fees and shadow execution schedule", 0.001, 0.001, 0.0002, 0.0002, 0
    )
    opts = {"event_at": EVENT, "as_of": NOW, "market": market(), "horizon": "1d", "regime": "normal"}
    result = analyze_surprise(**opts, empirical=estimate, costs=costs)
    assert result.expected_net == pytest.approx(0.0126)
    assert result.expected_net_interval == pytest.approx((-0.0124, 0.0226))
    assert result.scores.empirical_edge > 0
    assert result.scores.catalyst is None
    for blocked in (
        replace(estimate, kind="event_study_car"),
        replace(estimate, kind="llm_estimate"),
        replace(estimate, regime="volatile"),
        replace(estimate, direction="short"),
        replace(estimate, cutoff=EVENT),
        replace(estimate, effective_clusters=2),
    ):
        assert analyze_surprise(**opts, empirical=blocked, costs=costs).expected_net is None
    assert (
        analyze_surprise(**opts, empirical=estimate, costs=replace(costs, borrow=None)).expected_net is None
    )


def exposure():
    return ExposurePath(
        "trade",
        "TariffCode",
        "7208",
        "steel",
        "NUE",
        "Ticker",
        "positive",
        0.7,
        severity=0.8,
        conditions=("tariff is in force",),
    )


def sample(path, key, hour, value, *, cluster=None, source="recorded market returns", **flags):
    t = EVENT + timedelta(hours=hour)
    return CARObservation(
        path.key,
        key,
        cluster or key,
        t,
        t + timedelta(hours=1, minutes=30),
        t + timedelta(hours=2),
        value,
        "1h",
        "normal",
        source,
        "feed-v1",
        observed=flags.get("observed", True),
    )


def test_exposure_merges_overlaps_claim_clusters_and_event_revisions():
    path = exposure()
    observations = [
        sample(path, "first", 0, 0.02, cluster="tariff"),
        sample(path, "overlap", 1, -0.02),
        sample(path, "same_policy", 4, 0.05, cluster="tariff"),
        sample(path, "independent", 8, 0.01),
        sample(path, "second_independent", 10, -0.01),
        sample(path, "synthetic", 12, 0.9, observed=False),
        sample(path, "future", 21, 0.9),
        sample(replace(path, target="7209"), "different_path", 0, 0.99),
    ]
    revised = replace(observations[3], available_at=EVENT + timedelta(hours=11), car=0.02)
    report = estimate_exposure(
        path,
        [*observations, revised],
        as_of=EVENT + timedelta(hours=20),
        horizon="1h",
        regime="normal",
        min_clusters=3,
        min_effective_clusters=2,
        prior_strength=4,
        resamples=199,
    )
    assert report.sample.observations == 5 and report.sample.clusters == 3
    assert report.sample.effective_clusters == pytest.approx(25 / 11)
    assert report.distribution.mean == pytest.approx(0.012)
    assert report.shrunk_car == pytest.approx(report.distribution.mean * report.shrinkage_data_weight)
    assert report.status == "observed_cluster_sample"
    assert report.interval is not None and report.sample_digest
    assert report.aligned_cluster_fraction == pytest.approx(2 / 3)
    assert report.rank_weight == pytest.approx(
        0.7 * (1 - report.shrinkage_data_weight) + 2 / 3 * report.shrinkage_data_weight
    )
    assert report.sample_sources == (("recorded market returns", "feed-v1"),)
    thin = estimate_exposure(
        path, observations[:3], as_of=NOW + timedelta(hours=20), horizon="1h", regime="normal"
    )
    assert thin.sample.clusters == 1 and thin.shrunk_car is None
    assert thin.rank_weight == path.seed_weight and thin.interval is None


def available(at, version="graph-v1"):
    return Availability(at, at, at, "graph research", version)


def test_exposure_path_identity_as_of_and_stale_prior_invalidation(tmp_path):
    path = exposure()
    different = replace(path, target="7209")
    changed = replace(path, seed_weight=0.5, conditions=("effective exemptions",))
    assert path.key == changed.key
    assert path.key != different.key
    store = PointInTimeStore(tmp_path / "research.duckdb")
    try:
        overlays = ExposureResearch(store)
        versions = overlays.capture_paths([path, different], available(PRIOR))
        assert len(versions) == 2
        assert overlays.as_of(PRIOR - timedelta(seconds=1), theme="trade") == []
        assert len(overlays.as_of(PRIOR, theme="trade", horizon="graph")) == 2
        observations = [sample(path, f"event-{i}", 4 * i, 0.01) for i in range(6)]
        at = EVENT + timedelta(days=2)
        kwargs = {"horizon": "1h", "regime": "normal", "resamples": 199}
        calibration = overlays.update(path, observations, available(at, "empirical-v1"), **kwargs)
        assert calibration.payload["properties"]["shrunk_car"] == pytest.approx(0.01 * 6 / 14)
        assert overlays.update(path, observations, available(at, "empirical-v1"), **kwargs) == calibration
        nxt = at + timedelta(hours=1)
        revised_prior = overlays.capture_paths([changed], available(nxt, "graph-v2"))[0]
        assert revised_prior.supersedes == versions[0].version_id
        assert overlays.as_of(at, theme="trade", path_key=path.key, horizon="1h") == [calibration]
        assert overlays.as_of(nxt, theme="trade", path_key=path.key, horizon="1h") == []
        with pytest.raises(ValueError, match="graph prior"):
            overlays.update(path, observations, available(nxt), **kwargs)
    finally:
        store.close()


def test_observation_hook_uses_measured_exit_membership_and_idempotent_vintage(tmp_path):
    path = exposure()
    store = PointInTimeStore(tmp_path / "observed.duckdb")
    try:
        overlays = ExposureResearch(store)
        prior = overlays.capture_paths([path], available(PRIOR))[0]
        membership_at = EVENT + timedelta(seconds=20)
        membership = Availability(
            EVENT,
            EVENT,
            membership_at,
            "official policy",
            "document-v1",
            event_at=EVENT,
        )
        overlays.link_event("test-event", "original-policy", "unclassified", [prior], {"NUE"}, membership)
        captured_at = EVENT + timedelta(hours=3)
        assert (
            overlays.observe_outcomes(
                "test-event",
                "NUE",
                {"1h": (EVENT + timedelta(seconds=5), 0.99)},
                observed_at=captured_at,
                data_source="observed bar feed",
            )
            == []
        )
        actual_exit = EVENT + timedelta(hours=1, minutes=5)
        measured = overlays.observe_outcomes(
            "test-event",
            "NUE",
            {"1h": (actual_exit, 0.031)},
            observed_at=captured_at,
            data_source="observed bar feed",
        )[0]
        assert measured.payload["properties"]["sample"]["observations"] == 1
        assert measured.payload["properties"]["shrunk_car"] is None
        outcome = store.scan_as_of(f"research.exposure_outcomes.{path.key}.1h", captured_at)
        assert outcome[0].payload["outcome_at"] == actual_exit.isoformat()
        assert outcome[0].available_at == captured_at
        duplicate = overlays.observe_outcomes(
            "test-event",
            "NUE",
            {"1h": (actual_exit, 0.10)},
            observed_at=captured_at + timedelta(minutes=3),
            data_source="observed bar feed",
        )
        assert duplicate == [measured]
        assert overlays.as_of(captured_at - timedelta(seconds=1), horizon="1h") == []
    finally:
        store.close()


def test_sizing_ignores_raw_car_and_reprices_a_valid_pit_estimate():
    from dataclasses import asdict
    from decimal import Decimal

    from portfolio.sizing import proposal_expectancy
    from research.surprise import validated_net

    record = {
        "event_at": EVENT.isoformat(),
        "as_of": NOW.isoformat(),
        "empirical": asdict(
            EmpiricalReturn(
                "matched_realized_returns",
                PRIOR,
                0.02,
                30,
                60,
                "out-of-sample paper returns",
                "1d",
                "unclassified",
                "long",
            )
        ),
        "costs": asdict(ExecutionCosts(NOW, "published execution assumptions", 0.001, 0.002, 0.0001, 0, 0)),
        "return_volatility": 0.08,
    }
    assert validated_net(
        record,
        event_at=EVENT,
        as_of=NOW - timedelta(seconds=1),
        horizon="1d",
        direction="long",
        spread=0.002,
    ) == (None, 0, None)
    payload = {
        "issued_at": NOW.isoformat(),
        "execution_event": {"published_at": EVENT.isoformat()},
        "quant": {"signals": [{"ticker": "NUE", "historical_car": {"1d": {"average_car": 0.55}}}]},
        "statistical_evidence": {"NUE": {"1d": {"effective_samples": 100, "return_volatility": 0.02}}},
    }
    assert proposal_expectancy(payload, "NUE", "1d", False, Decimal(".002")) == (None, 0, None)
    payload["research_surprise"] = {"NUE": {"1d": record}}
    net, independent, volatility = proposal_expectancy(payload, "NUE", "1d", False, Decimal(".002"))
    assert net == Decimal(".0159")
    assert independent == 30 and volatility == Decimal(".08")
    assert proposal_expectancy(payload, "NUE", "1d", True, Decimal(".002")) == (None, 0, None)


def test_pipeline_report_reads_actual_point_in_time_inputs(tmp_path):
    from types import SimpleNamespace

    from app.pipeline import Pipeline
    from common.models import RawEvent, Strategy, Trade

    store = PointInTimeStore(tmp_path / "pipeline.duckdb")
    try:
        pipeline = Pipeline(
            state=None,
            parser=None,
            funnel=None,
            graph=None,
            vector=None,
            quant=SimpleNamespace(benchmark="SPY"),
            router=None,
            client=None,
            batch_seconds=1,
            cloud_fraction=5,
            trusted_hosts=set(),
            use_bge=False,
            replay=True,
            pit=store,
        )
        metric = "t001:steel_import_rate"
        store.put_version(
            "research.policy_expectations",
            metric,
            {"kind": "rule_proxy", "value": 15, "unit": "%"},
            available(PRIOR, "prior-v1"),
        )
        store.put_version(
            "research.policy_expectations",
            metric,
            {"kind": "observable", "value": 99, "unit": "%"},
            available(NOW, "late-v1"),
        )
        store.put_version(
            "research.policy_scales",
            metric,
            {"kind": "observable", "value": 2, "unit": "pp"},
            available(PRIOR, "scale-v1"),
        )
        key = "NUE:1d:long"
        store.put_version(
            "research.expected_returns",
            key,
            {
                "estimate": {
                    "kind": "matched_realized_returns",
                    "gross_mean": 0.02,
                    "effective_clusters": 23,
                    "observations": 31,
                    "horizon": "1d",
                    "regime": "unclassified",
                    "direction": "long",
                }
            },
            available(PRIOR, "expected-v1"),
        )
        store.put_version(
            "research.execution_costs",
            key,
            {
                "components": {
                    "spread": 0.001,
                    "slippage": 0.002,
                    "commission": 0.0001,
                    "financing": 0,
                    "borrow": 0,
                }
            },
            available(NOW, "cost-v1"),
        )
        event = RawEvent(
            source="official",
            topic="raw.policy",
            title="Steel import duties",
            url="https://www.federalregister.gov/d/2025-06063",
            published_at=EVENT,
            metadata={"timestamp_precision": "timestamp", "policy_metric": {"name": metric, "value": "20%"}},
        )
        strategy = Strategy(
            summary="Tariff fixture",
            rhetoric_probability=0.2,
            implementation_probability=0.8,
            implementation_reason="Underlying source is an official order",
            bull_case="Domestic producers",
            bear_case="Retaliation",
            falsifiers=["Court stay"],
            trades=[
                Trade(
                    ticker="NUE",
                    direction="long",
                    exposure="direct",
                    horizon="1d",
                    stop_loss_pct=2,
                    rationale="Steel",
                    invalidation="Policy stay",
                )
            ],
        )
        marks = {
            "NUE": {
                "status": "available",
                "timestamp": NOW.isoformat(),
                "move_15m_pct": 4,
                "best_bid_offer": {
                    "timestamp": NOW.isoformat(),
                    "bid": 100,
                    "ask": 100.02,
                    "bid_size": 200,
                    "ask_size": 200,
                    "source": "IEX REST fixture",
                },
            },
            "SPY": {"status": "available", "timestamp": NOW.isoformat(), "move_15m_pct": 1},
        }
        result = pipeline.surprise(event, strategy, marks, NOW, {"execution_parsed_at": EVENT.isoformat()})
        report = result["NUE"]["1d"]
        assert report["prior"]["value"]["value"] == pytest.approx(0.15)
        assert report["evidence_quality"] == "proxy"
        assert report["standardized_surprise"] == pytest.approx(2.5)
        assert report["market"]["price_in"] == "elevated"
        assert report["market"]["liquidity"] == "unavailable"
        assert report["expected_net"] == pytest.approx(0.0169)
    finally:
        store.close()
