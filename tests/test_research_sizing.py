import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from portfolio.sizing import allocate, approved_probability
from research.adaptive import TRADE_TARGET
from research.agent import Experiment, run_experiment

STAMP = datetime(2026, 4, 1, 15, tzinfo=UTC)
D = Decimal


def test_adaptive_allocation_respects_evidence_and_hard_caps():
    options = {"cap": D(4), "expected_net": D(".10"), "independent_samples": 50, "calibrated_confidence": D(".9"),
                   "return_volatility": D(".02"), "spread": D(".001"), "drawdown": D(0), "vix": None,
                   "policy_uncertainty": D(0), "horizon": "1h", "risk_correlation": D(0)}
    assert allocate(**options).leverage == 4
    assert allocate(**{**options, "cap": D(8)}).leverage == 4
    assert allocate(**{**options, "horizon": "1d"}).leverage == 2
    assert allocate(**{**options, "calibrated_confidence": None}).leverage == 1
    assert allocate(**{**options, "expected_net": D("-.01")}).leverage == 0
    assert allocate(**{**options, "spread": D(".02")}).leverage == 0


def test_calibration_uses_hash_target_version_and_fitting_cutoff(tmp_path):
    fitted = {
        "target": TRADE_TARGET, "model_version": "signed-v1", "fitted_at": STAMP.isoformat(),
        "training_cutoff": (STAMP - timedelta(days=1)).isoformat(), "training_samples": 111,
        "validation_samples": 22, "slope": 1.1, "intercept": .2, "baseline_brier": .3, "validation_brier": .2,
        "baseline_log_loss": .7, "validation_log_loss": .6,
    }
    body = {
        "calibration": {"reason": "eligible_for_review", "model": fitted},
        "calibration_metrics": {"mode": "forward", "target": TRADE_TARGET},
    }
    raw = json.dumps(body).encode()
    digest = hashlib.sha256(raw).hexdigest()
    directory = tmp_path / "research" / "calibration"
    directory.mkdir(parents=True)
    saved = directory / (digest + ".json")
    saved.write_bytes(raw)
    assert approved_probability(tmp_path, digest, "signed-v1", D(".7"), STAMP) > D(".7")
    assert approved_probability(tmp_path, digest, "other-v1", D(".7"), STAMP) is None
    assert approved_probability(tmp_path, digest, "signed-v1", D(".7"), STAMP - timedelta(hours=1)) is None
    saved.write_bytes(raw + b" ")
    assert approved_probability(tmp_path, digest, "signed-v1", D(".7"), STAMP) is None


async def test_experiment_rejects_parameters_outside_approved_simulation_space(tmp_path):
    spec = Experiment(experiment_id="latency", question="How sensitive is event performance to latency?",
                      falsified_if="Return dispersion remains very narrow", slippage_bps=[2], latency_ms=[60001])
    with pytest.raises(ValueError, match="Latency"):
        await run_experiment(spec, tmp_path / "would_not_be_read.json")
