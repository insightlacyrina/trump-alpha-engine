import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from research.registry import STAGES, Candidate, Registry, ReviewEvidence
from research.replay import portfolio_replay
from research.validation import Observation, dataset, locked, parameter_grid, purged_folds, seal, walk_forward

START = datetime(2025, 4, 4, 15, 18, tzinfo=UTC)


def sample(days: int) -> dict:
    signal = START + timedelta(days=days)
    return {
        "id": str(days),
        "available_at": signal.isoformat(),
        "signal_at": signal.isoformat(),
        "outcome_at": (signal + timedelta(days=2)).isoformat(),
        "confidence": 0.7,
        "net_return": 0.01,
    }


def test_quarantine_future_and_seal_mutation(tmp_path):
    row = sample(2)
    with pytest.raises(ValueError, match="point-in-time"):
        Observation.from_row({**row, "available_at": sample(3)["available_at"]})
    dataset = tmp_path / "sample.json"
    manifest = tmp_path / "manifest.json"
    dataset.write_text(
        json.dumps(
            {"mode": "offline_fixture", "data_version": "v1", "observations": [sample(n) for n in range(20)]}
        )
    )
    seal(dataset, manifest, START + timedelta(days=6), START + timedelta(days=12))
    _, subsets = locked(dataset, manifest)
    assert {key: len(subset) for key, subset in subsets.items()} == {
        "training": 4,
        "validation": 4,
        "test": 8,
    }
    dataset.write_bytes(dataset.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="changed"):
        locked(dataset, manifest)


def test_purging_and_walk_forward():
    rows = [Observation.from_row(sample(n)) for n in range(30)]
    for training, held in purged_folds(rows, 5, timedelta(days=1)):
        assert all(
            r.outcome_at < held[0].signal_at or r.signal_at > held[-1].outcome_at + timedelta(days=1)
            for r in training
        )
    windows = list(walk_forward(rows, timedelta(days=10), timedelta(days=5), timedelta(days=1)))
    assert windows
    assert all(training[-1].outcome_at < test[0].signal_at - timedelta(days=1) for training, test in windows)


def test_seal_respects_actual_label_receipt_and_manifests_are_pinned(tmp_path):
    records = [{**sample(day), "outcome_available_at": sample(day + 2)["signal_at"]} for day in range(20)]
    records[3]["outcome_available_at"] = sample(10)["signal_at"]
    records[13]["outcome_available_at"] = sample(17)["signal_at"]
    source = tmp_path / "realized.json"
    manifest_path = tmp_path / "sealed.json"
    source.write_text(
        json.dumps(
            {
                "mode": "forward_paper",
                "data_version": "v1",
                "observations": records,
            }
        )
    )
    before = START + timedelta(days=6)
    test = START + timedelta(days=12)
    freeze = START + timedelta(days=16)
    pinned = seal(source, manifest_path, before, test, as_of=freeze)
    read, split = locked(source, manifest_path)
    assert pinned == read
    assert {row.identity for row in split["training"]} == {"0", "1", "2"}
    assert {row.identity for row in split["test"]} == {"12", "14"}
    assert pinned["as_of"] == freeze.isoformat()
    assert pinned["sizes"] == {"training": 3, "validation": 4, "test": 2}
    with pytest.raises(FileExistsError):
        seal(source, manifest_path, before, test, as_of=freeze)
    manifest_path.write_text(json.dumps({**pinned, "test_at": sample(11)["signal_at"]}))
    with pytest.raises(ValueError, match="manifest has changed"):
        locked(source, manifest_path)
    records[0].pop("outcome_available_at")
    source.write_text(
        json.dumps(
            {
                "mode": "forward_paper",
                "data_version": "v1",
                "observations": records,
            }
        )
    )
    with pytest.raises(ValueError, match="require outcome_available_at"):
        dataset(source)


def test_purged_folds_never_fit_future_and_walk_forward_uses_frozen_test_cohorts():
    day = timedelta(days=1)
    rows = [Observation.from_row(sample(n)) for n in range(30)]
    rows[3] = replace(rows[3], outcome_available_at=START + 12 * day)
    rows[10] = replace(rows[10], outcome_available_at=START + 17 * day)
    rows.extend([replace(rows[8], identity="same-time")])
    folds = list(purged_folds(list(reversed(rows)), 5, day))
    assert [len(test) for _, test in folds] == [6, 7, 6, 6, 6]
    for training, test in folds:
        assert all(row.outcome_available_at < test[0].signal_at - day for row in training)
    assert folds[0][0] == []
    assert any(
        row.signal_at > held[-1].signal_at
        for training, held in purged_folds(rows, 5, day, symmetric_diagnostic=True)
        for row in training
    )
    early = list(walk_forward(rows, 10 * day, 5 * day, day, as_of=START + 16 * day))
    late = list(walk_forward(rows, 10 * day, 5 * day, day, as_of=START + 17 * day))
    assert "3" not in {row.identity for row in early[0][0]}
    assert "10" not in {row.identity for row in early[0][1]}
    assert "10" in {row.identity for row in late[0][1]}
    assert "14" in {row.identity for row in early[0][1]}
    assert parameter_grid(rows, (0.7,)) == parameter_grid(list(reversed(rows)), (0.7,))


@pytest.mark.asyncio
async def test_pit_portfolio_replay_is_deterministic():
    from app.dry_run import run_dry_run

    policy = (await run_dry_run())["result"]
    timeline = [START + timedelta(seconds=n) for n in range(8)]
    tape = [
        {
            "ticker": ticker,
            "timestamp": at,
            "received_at": at,
            "bid": 49.9,
            "ask": 50.1,
            "ask_size": 5,
            "bid_size": 5,
            "source": "alpaca_ws",
            "feed": "iex",
            "realtime": True,
            "conditions": ["R"],
        }
        for at in timeline
        for ticker in ("SLX", "SPY", "QQQ")
    ]
    item = {
        "mode": "offline_fixture",
        "data_version": "test-v1",
        "quotes": tape,
        "events": [
            {"available_at": START, "event_id": policy["execution_event"]["event_id"], "payload": policy},
        ],
        "fx": [
            {
                "available_at": START,
                "observed_at": START - timedelta(days=1),
                "rate": "7.2",
                "url": "https://example.org/fx",
                "source": "offline_fixture",
            }
        ],
    }
    blocked = await portfolio_replay(item)
    assert next(row["fills"] for row in blocked["report"]["accounts"] if row["code"] == "A") == 0
    first = await portfolio_replay(item, block_chase_risk=False)
    assert first == await portfolio_replay(item, block_chase_risk=False)
    accounts = {row["code"]: row for row in first["report"]["accounts"]}
    assert accounts["A"]["fills"] > 0 and accounts["F"]["fills"] == 0
    assert accounts["F"]["nav_cny"] == 10000
    assert accounts["MKT2"]["fills"] > 0
    historical = await portfolio_replay({**item, "mode": "historical_modern_llm"})
    assert historical["modern_llm_knowledge"]
    with pytest.raises(ValueError, match="inference unavailable"):
        await portfolio_replay(
            {**item, "events": [{**item["events"][0], "available_at": START - timedelta(days=2)}]}
        )


def test_candidate_review_and_rollback(tmp_path):
    digest = "a" * 64
    artifact = tmp_path / "review.json"
    with Registry(tmp_path / "registry.db") as registry:
        for version in ("a", "b"):
            candidate = Candidate(
                version=version,
                hypothesis="The alternative reduces execution drawdown",
                experiment_id="valid-01",
                dataset_sha256=digest,
                challenger_scale=".95",
                min_confidence=".70",
            )
            registry.register(candidate)
            for stage in STAGES[1:]:
                mode = (
                    "forward_paper"
                    if stage in {"shadow", "approved", "deployed"}
                    else "historical_point_in_time"
                )
                evidence = ReviewEvidence(
                    version=version,
                    stage=stage,
                    dataset_sha256=digest,
                    mode=mode,
                    observations=40,
                    actor="reviewer",
                    summary="Independent artifact verified for this stage",
                )
                artifact.write_text(evidence.model_dump_json())
                if stage == "approved":
                    with pytest.raises(ValueError, match="identity"):
                        registry.advance(version, stage, artifact, actor="other")
                if stage == "out_of_sample":
                    artifact.write_text(
                        evidence.model_copy(update={"mode": "offline_fixture"}).model_dump_json()
                    )
                    with pytest.raises(ValueError, match="point-in-time"):
                        registry.advance(version, stage, artifact, actor="reviewer")
                    artifact.write_text(evidence.model_dump_json())
                registry.advance(version, stage, artifact, actor="reviewer")
        assert registry.champion().version == "b"
        assert registry.rollback(actor="operator") == "a"
        assert registry.champion().version == "a"
        assert registry.status()["audit"][0]["stage"] == "rolled_back"
        assert registry.rollback(actor="operator") is None
        assert registry.champion() is None
        with pytest.raises(ValueError):
            Candidate.model_validate({**candidate.model_dump(), "intraday_leverage": 5})
