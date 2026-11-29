from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from research.adaptive import (
    TARGET,
    TARGETS,
    TRADE_TARGET,
    Outcome,
    OutcomeEvidence,
    calibrate,
    detect_drift,
    evaluate_calibration,
    propose_leverage,
    score_predictions,
)
from research.attribution import AttributionSample, attribute, samples_from_marks

START = datetime(2025, 1, 1, 17, tzinfo=UTC)
DAY = timedelta(days=1)


def observation(i, score, outcome, *, delay=timedelta(0), mode="forward", target=TARGET):
    predicted = START + i * DAY
    due = predicted + TARGETS[target].horizon
    observed = due + delay
    if mode == "offline_fixture":
        evidence = OutcomeEvidence("fixture", f"sample-{i}")
    elif target == TRADE_TARGET:
        evidence = OutcomeEvidence("execution_ledger", f"observable-{i}", verified_through=due)
    elif outcome:
        evidence = OutcomeEvidence(
            "official_enactment",
            f"document-{i}",
            "https://www.federalregister.gov/example",
            event_at=predicted + DAY,
        )
    else:
        evidence = OutcomeEvidence(
            "official_coverage",
            f"coverage-{i}",
            "https://www.federalregister.gov/example",
            verified_through=due,
        )
    return Outcome(
        f"prediction-{i}",
        score,
        target,
        predicted,
        due,
        outcome,
        observed,
        provenance=evidence,
        mode=mode,
        model_version="classifier-v1",
    )


def test_only_observed_mature_objective_labels_enter_probability_metrics():
    deployed = observation(0, 0.8, True)
    no_change = observation(1, 0.2, False)
    delayed = observation(2, 0.9, True, delay=DAY * 5)
    unsupported = replace(observation(3, 0.8, True), provenance=None)
    pending = observation(20, 0.8, True)
    offline = observation(4, 1, False, mode="offline_fixture")
    duplicates = [deployed, deployed, no_change, delayed, unsupported, pending, offline]
    report = score_predictions(duplicates, START + DAY * 34)
    assert (report.predictions, report.due, report.mature, report.unknown, report.pending) == (5, 4, 2, 2, 1)
    assert report.positives == 1
    assert report.brier_score == pytest.approx(0.04)
    assert report.log_loss == pytest.approx(0.22314355131420976)
    assert report.expected_calibration_error == pytest.approx(0.2)
    assert report.bins[8].count == 1 and report.bins[8].observed_rate_ci95 is not None
    assert report.bins[0].observed_rate is None
    assert score_predictions(duplicates, START + DAY * 38).mature == 3
    fixture = score_predictions(duplicates, START + DAY * 38, mode="offline_fixture")
    assert fixture.mature == 1 and fixture.brier_score == 1
    assert fixture.log_loss < 14
    with pytest.raises(ValueError, match="fixed"):
        replace(deployed, due_at=deployed.due_at - DAY)
    with pytest.raises(ValueError, match="precedes"):
        replace(deployed, observed_at=deployed.due_at - DAY)


def test_calibration_only_releases_forward_supported_and_chronologically_valid_model():
    experiment = [observation(i, 0.9 if i % 8 < 4 else 0.1, i % 8 < 3 or i % 8 == 4) for i in range(240)]
    as_of = START + 300 * DAY
    decision = evaluate_calibration(experiment, as_of)
    model = decision.model
    assert decision.reason == "eligible_for_review"
    assert model.slope < 1 and model.slope >= 0.75
    assert model.training_samples >= 100 and model.validation_samples >= 20
    assert model.validation_brier < model.baseline_brier
    assert model.validation_log_loss < model.baseline_log_loss
    assert model.predict(0.8, at=as_of) < 0.8
    with pytest.raises(ValueError, match="before"):
        model.predict(0.8, at=as_of - DAY)
    assert evaluate_calibration(experiment, as_of + DAY, previous=model).reason == "cadence_not_elapsed"
    fixture = [
        replace(row, mode="offline_fixture", provenance=OutcomeEvidence("fixture", row.prediction_id))
        for row in experiment
    ]
    assert calibrate(fixture, as_of) is None
    assert calibrate(experiment[:50], as_of) is None
    with pytest.raises(ValueError, match="stability"):
        calibrate(experiment, as_of, min_per_class=5)

    # A late correction cannot rewrite the training side of the historical split.
    first = experiment[6]
    updated = replace(
        first,
        outcome=True,
        observed_at=as_of - DAY,
        provenance=observation(6, first.score, True).provenance,
    )
    assert calibrate([*experiment, updated], as_of) == model


def test_repeated_drift_supports_review_only_leverage_reduction():
    measurements = [
        observation(i, 0.8 if i % 2 == 0 else 0.2, i % 2 == (0 if i <= 90 else 1)) for i in range(1, 121)
    ]
    cutoff = START + 150 * DAY
    drift = detect_drift(measurements, cutoff)
    report = score_predictions(measurements, cutoff)
    assert (drift.reference_samples, drift.recent_samples, drift.status) == (90, 30, "drifting")
    assert drift.brier_change == pytest.approx(0.6)
    assert drift.population_shift is False
    proposal = propose_leverage(report, drift)
    assert (proposal.intraday, proposal.overnight, proposal.action) == (3, 1.5, "reduce")
    assert proposal.requires_review
    assert propose_leverage(report, drift, current_intraday=8, current_overnight=4).intraday == 4
    fixture = [
        replace(row, mode="offline_fixture", provenance=OutcomeEvidence("fixture", row.prediction_id))
        for row in measurements
    ]
    assert (
        propose_leverage(
            score_predictions(fixture, cutoff, mode="offline_fixture"),
            detect_drift(fixture, cutoff, mode="offline_fixture"),
        ).action
        == "hold"
    )
    first = observation(0, 0.7, True, target=TRADE_TARGET)
    assert score_predictions([first], START + DAY, target=TRADE_TARGET).mature == 1


def test_attribution_preserves_unknowns_across_calendar_intervals_and_accounts():
    monday = datetime(2025, 3, 3, 16, tzinfo=UTC)
    second = monday + DAY
    a = AttributionSample(
        "a",
        monday,
        monday,
        D(-100),
        {"fx": D(-20), "commission": D(-2)},
        "broker",
        {"fx": "quoted_fx"},
        "X",
    )
    b = AttributionSample(
        "b",
        second,
        second,
        D(40),
        {"market": D(33), "commission": D(0)},
        "ledger",
        account_id="X",
    )
    later = replace(b, available_at=second + DAY * 2, components={"market": D(35), "commission": D(0)})
    unknown = AttributionSample(
        "missing",
        second,
        second,
        None,
        {"commission": D(-4)},
        "ledger",
        account_id="Y",
    )
    assert len(attribute([a, b, later, unknown], second, period="day")) == 3
    weekly = attribute([a, b, later, unknown], second, period="week", account_id="X")[0]
    assert weekly.start.weekday() == 0
    assert weekly.total_pnl_cny == D(-60)
    assert weekly.explained_on_known_total_cny == D(11)
    assert weekly.unattributed_on_known_total_cny == D(-71)
    assert weekly.calendar_closed is False
    fields = {component.component: component for component in weekly.components}
    assert (fields["commission"].known_pnl_cny, fields["commission"].known_samples) == (D(-2), 2)
    assert fields["signal"].known_pnl_cny is None and fields["signal"].unknown_samples == 2
    assert fields["market"].known_samples == 1 and fields["market"].unknown_samples == 1
    assert fields["fx"].methods == ("quoted_fx",)
    monthly = attribute([a, b, later], second + 40 * DAY, period="month")[0]
    assert monthly.calendar_closed
    assert monthly.explained_on_known_total_cny == D(13)
    absent = attribute([unknown], second)[0]
    assert absent.total_pnl_cny is None and absent.unattributed_on_known_total_cny is None


def test_mark_attribution_uses_signed_explicit_accounting_components():
    first = {
        "at": START,
        "account_id": "A",
        "equity_cny": "10000",
        "fx_pnl_cny": "0",
        "commissions_usd": "0",
        "borrow_fees_usd": "0",
        "slippage_usd": "0",
    }
    second = {
        **first,
        "at": START + DAY,
        "available_at": START + DAY * 2,
        "equity_cny": "9940",
        "fx_pnl_cny": "-21",
        "commissions_usd": "2",
        "borrow_fees_usd": "1",
        "slippage_usd": "3",
    }
    samples = samples_from_marks([second, first], D(7))
    assert attribute(samples, START + DAY) == []
    report = attribute(samples, START + DAY * 2)[0]
    items = {row.component: row.known_pnl_cny for row in report.components}
    assert {"fx": D(-21), "commission": D(-14), "borrow_fee": D(-7)}.items() <= items.items()
    assert items["execution_slippage"] is None
    assert report.unattributed_on_known_total_cny == D(-18)
    explicit = samples_from_marks([first, second], D(7), slippage_observed=True)[0]
    assert explicit.components["execution_slippage"] == D(-21)
