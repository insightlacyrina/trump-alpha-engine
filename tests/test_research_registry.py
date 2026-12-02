import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from portfolio.decision import Decision
from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger
from portfolio.types import OrderRequest
from research.governance import GatePolicy
from research.registry import Candidate, Registry
from research.validation import seal

KEY = b"reviewer-credential-for-isolated-tests-only"
REVIEW = {"actor": "operator", "reviewer_key": KEY}
HISTORY = datetime(2025, 1, 3, 16, tzinfo=UTC)
PILOT = datetime(2026, 11, 25, 15, tzinfo=UTC)
D = Decimal
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)
SOURCE = "https://www.federalregister.gov/fixture-public-document"


def history(tmp_path, *, overlap=False, mode="historical_point_in_time", loss=False):
    rows = []
    for index in range(90):
        timestamp = HISTORY + DAY * index
        cluster = f"policy-group-{index}"
        if overlap and index == 65:
            cluster = "policy-group-19" if overlap == "purged" else "policy-group-7"
        gross = -0.03 if loss and index > 60 else 0.01
        rows.append(
            {
                "id": f"observed-{index}",
                "source_event_id": f"historical-policy-{index}",
                "event_cluster": cluster,
                "signal_at": timestamp.isoformat(),
                "available_at": timestamp.isoformat(),
                "outcome_at": (timestamp + DAY).isoformat(),
                "outcome_available_at": (timestamp + DAY).isoformat(),
                "confidence": 0.8,
                "gross_return": gross,
                "cost_return": 0.001,
                "net_return": gross - 0.001,
            }
        )
    data, split = tmp_path / "history.json", tmp_path / "split.json"
    data.write_text(json.dumps({"mode": mode, "data_version": "fixture-dataset-v1", "observations": rows}))
    return data, split, seal(data, split, HISTORY + 20 * DAY, HISTORY + 40 * DAY)


def candidate(version, manifest):
    return Candidate(
        version=version,
        hypothesis="The alternative reduces execution drawdown",
        experiment_id="valid-01",
        dataset_sha256=manifest["hash"],
        challenger_scale=".95",
        min_confidence=".70",
    )


def register(registry, tmp_path, version, **options):
    data, split, manifest = history(tmp_path, **options)
    registry.register(
        candidate(version, manifest),
        dataset_path=data,
        split_path=split,
        policy=GatePolicy(split_sha256=manifest["split_sha256"]),
        **REVIEW,
    )
    return data, split, manifest


def _shadow_fill(ledger, order, price, at, *, witness=True):
    t = at - timedelta(milliseconds=20)
    n = (t - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)
    nanoseconds = n * 1_000
    buy = order.quantity > 0
    bucket = hashlib.sha256(f"{order.symbol}|{nanoseconds}|{buy}".encode()).hexdigest()[:28]
    suffix = hashlib.sha256(order.order_id.encode()).hexdigest()[:24]
    ledger.reserve_order(order)
    ledger.apply_fill(
        order.order_id,
        f"shadow:{bucket}:{suffix}",
        order.quantity,
        D(price),
        at,
        execution_witness={
            "ticker": order.symbol,
            "timestamp": t,
            "timestamp_ns": nanoseconds,
            "received_at": t + timedelta(milliseconds=5),
            "connection": 1,
            "source": "alpaca_ws",
            "realtime": True,
            "feed": "iex",
            "conditions": ["R"],
            "bid_size": 100,
            "ask_size": 100,
            "bid": price,
            "ask": price,
        }
        if witness
        else None,
    )


def _shadow_book(root, version, *, events=20, mode=None, first_cluster=None, witness=True, foreign=False):
    ledger = PortfolioLedger(root / "portfolio.sqlite3")
    journal = DecisionJournal(root / "portfolio_events.sqlite3")
    owner = f"SHADOW:{version}"
    try:
        ledger.open_account(owner, D(8), PILOT, kind="shadow")
        ledger.mark(owner, {}, D(8), PILOT, "shadow-start")
        for index in range(events):
            event_id = f"forward-policy-{index}"
            identifier = f"forward-entry-{index}"
            label = "shadow:other" if foreign and index == 0 else f"shadow:{version}"
            time = PILOT + timedelta(minutes=index + 1)
            signal_at = time + 4 * SECOND
            event = {
                "event_id": event_id,
                "published_at": time.isoformat(),
                "source_urls": [SOURCE],
                "first_seen_at": (time + SECOND).isoformat(),
                "parsed_at": (time + 2 * SECOND).isoformat(),
                "inferred_at": (time + 3 * SECOND).isoformat(),
                "public_verified": True,
                "policy_cluster_id": first_cluster if first_cluster and index == 0 else event_id,
            }
            body = {"execution_event": event}
            if mode:
                body["mode"] = mode
            journal.accept(event_id, json.dumps(body), time + 3 * SECOND)
            journal.prepare(
                Decision(
                    id=identifier,
                    account_id=owner,
                    event_id=event_id,
                    event_type="executive_order",
                    source_urls=[SOURCE],
                    published_at=time,
                    first_seen_at=time + SECOND,
                    parsed_at=time + 2 * SECOND,
                    inferred_at=time + 3 * SECOND,
                    decided_at=signal_at,
                    symbol="SPY",
                    action="open_long",
                    leverage=D(1),
                    confidence=D(".8"),
                    catalyst_strength=D(".7"),
                    expected_horizon="1h",
                    expected_return=None,
                    invalidation_conditions=[],
                    entry_conditions=[],
                    exit_conditions=[],
                    position_size=D(1),
                    decision_reason="forward test event",
                    strategy_version=label,
                    sector="industry",
                    stop_loss_pct=D(5),
                    price_hint=D(100),
                )
            )
            _shadow_fill(
                ledger,
                OrderRequest(
                    identifier,
                    owner,
                    "SPY",
                    D(1),
                    "market",
                    signal_at + SECOND,
                    D(100),
                    event_id=event_id,
                    strategy_version=label,
                ),
                100,
                signal_at + 2 * SECOND,
                witness=witness,
            )
            _shadow_fill(
                ledger,
                OrderRequest(
                    f"forward-exit-{index}",
                    owner,
                    "SPY",
                    D(-1),
                    "market",
                    signal_at + 7 * SECOND,
                    D(101),
                    reduce_only=True,
                    strategy_version="execution-risk-v1",
                ),
                101,
                signal_at + 8 * SECOND,
                witness=witness,
            )
        ledger.mark(owner, {}, D(8), PILOT + timedelta(minutes=events + 1), "shadow-end")
    finally:
        journal.close()
        ledger.close()


def historical_gates(registry, version="trial"):
    for stage in ("experiment", "out_of_sample", "risk_review"):
        registry.advance(version, stage, **REVIEW)


def test_prefixed_historical_inputs_and_actor_controlled_independent_evaluation(tmp_path):
    with Registry(tmp_path / "registry.sqlite3", clock=lambda: PILOT) as registry:
        registry.enroll_reviewer("operator", KEY)
        data, split, _ = register(registry, tmp_path, "trial")
        assert registry.shadow_candidates() == ()
        with pytest.raises(ValueError, match="sequence"):
            registry.evaluate("trial", "out_of_sample")
        with pytest.raises(ValueError, match="Reviewer identity"):
            registry.advance("trial", "experiment", actor="intruder", reviewer_key=KEY)
        with pytest.raises(ValueError, match="private key"):
            registry.advance("trial", "experiment", actor="operator", reviewer_key=b"x" * 32)
        artifact = tmp_path / "attested.json"
        artifact.write_text("null")
        with pytest.raises(ValueError, match="JSON alone"):
            registry.advance("trial", "experiment", artifact, **REVIEW)
        generated = registry.evaluate("trial", "experiment")
        assert generated["passed"]
        artifact.write_text(json.dumps({**generated, "training": {"observations": 99_999}}))
        with pytest.raises(ValueError, match="recomputed"):
            registry.advance("trial", "experiment", artifact, **REVIEW)
        artifact.write_text(json.dumps(generated))
        registry.advance("trial", "experiment", artifact, **REVIEW)
        assert registry.evaluate("trial", "out_of_sample")["locked_test"]["clusters"] == 50
        split_contents = split.read_text()
        split.write_text(split_contents.replace("+00:00", "Z", 1))
        with pytest.raises(ValueError, match="manifest has changed"):
            registry.advance("trial", "out_of_sample", **REVIEW)
        split.write_text(split_contents)
        data.write_text(data.read_text() + "\n")
        with pytest.raises(ValueError, match="dataset has changed"):
            registry.advance("trial", "out_of_sample", **REVIEW)


def test_historical_gates_reject_misattributed_modern_mode_event_overlap_and_risk(tmp_path):
    for name, options, message in (
        ("modern", {"mode": "historical_modern_llm"}, "point-in-time"),
        ("overlap", {"overlap": True}, "cluster overlaps"),
        ("purged-overlap", {"overlap": "purged"}, "cluster overlaps"),
    ):
        root = tmp_path / name
        root.mkdir()
        with Registry(root / "registry.sqlite3", clock=lambda: PILOT) as registry:
            registry.enroll_reviewer("operator", KEY)
            with pytest.raises(ValueError, match=message):
                register(registry, root, "trial", **options)
            assert registry.status()["candidates"] == []
    root = tmp_path / "risk"
    root.mkdir()
    with Registry(root / "registry.sqlite3", clock=lambda: PILOT) as registry:
        registry.enroll_reviewer("operator", KEY)
        register(registry, root, "trial", loss=True)
        registry.advance("trial", "experiment", **REVIEW)
        oos = registry.evaluate("trial", "out_of_sample")
        assert not oos["locked_test"]["checks"]["net_return_after_cost_stress"]
        with pytest.raises(ValueError, match="failed the pinned"):
            registry.advance("trial", "out_of_sample", **REVIEW)


def test_new_calibration_hash_cannot_bypass_independent_verification(tmp_path):
    data, split, manifest = history(tmp_path)
    raw = candidate("trial", manifest).model_copy(update={"calibration_sha256": "b" * 64})
    with Registry(tmp_path / "registry.sqlite3", clock=lambda: PILOT) as registry:
        registry.enroll_reviewer("operator", KEY)
        registry.register(raw.model_copy(update={"version": "prior"}))
        with registry.db:
            registry.db.execute("UPDATE champion SET active='prior' WHERE id=1")
        assert registry.champion().calibration_sha256 == "b" * 64
        with pytest.raises(ValueError, match="independent mature-outcome verification"):
            registry.register(
                raw,
                dataset_path=data,
                split_path=split,
                policy=GatePolicy(split_sha256=manifest["split_sha256"]),
                **REVIEW,
            )
        assert registry.champion().version == "prior"


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"mode": "offline_fixture"}, "fixture"),
        ({"first_cluster": "policy-group-7"}, "overlaps"),
        ({"witness": False}, "broker-feed provenance"),
        ({"foreign": True}, "another candidate"),
    ],
)
def test_shadow_gate_rejects_unrelated_versions_or_nonforward_provenance(tmp_path, options, message):
    now = [PILOT]
    with Registry(tmp_path / "registry.sqlite3", clock=lambda: now[0]) as registry:
        registry.enroll_reviewer("operator", KEY)
        register(registry, tmp_path, "trial")
        historical_gates(registry)
        assert [item.version for item in registry.shadow_candidates()] == ["trial"]
        now[0] += timedelta(hours=1)
        _shadow_book(tmp_path, "trial", events=1, **options)
        with pytest.raises(ValueError, match=message):
            registry.advance("trial", "shadow", **REVIEW)
        assert registry.champion() is None


def test_shadow_is_recomputed_and_observed_rollback_keeps_legacy_champion(tmp_path):
    now = [PILOT]
    path = tmp_path / "registry.sqlite3"
    with Registry(path, clock=lambda: now[0]) as registry:
        registry.enroll_reviewer("operator", KEY)
        _, _, manifest = register(registry, tmp_path, "trial")
        registry.register(candidate("prior", manifest))
        with registry.db:
            registry.db.execute("UPDATE candidates SET stage=6 WHERE version='prior'")
            registry.db.execute("UPDATE champion SET active='prior' WHERE id=1")
        assert registry.champion().version == "prior"
        historical_gates(registry)
        assert registry.champion().version == "prior"
        now[0] += timedelta(hours=1)
        with pytest.raises(ValueError, match="Canonical live"):
            registry.advance("trial", "shadow", **REVIEW)
        _shadow_book(tmp_path, "trial")
        shadow = registry.evaluate("trial", "shadow")
        assert shadow["passed"] and shadow["shadow"]["closed_events"] == 20
        assert D(shadow["shadow"]["net_return_usd"]) > 0
        registry.advance("trial", "shadow", **REVIEW)
        book = tmp_path / "portfolio.sqlite3"
        with closing(sqlite3.connect(book)) as db, db:
            original = db.execute(
                "SELECT data FROM marks WHERE account_id='SHADOW:trial' AND mark_id='shadow-end'"
            ).fetchone()[0]
            db.execute(
                "UPDATE marks SET data=? WHERE account_id='SHADOW:trial' AND mark_id='shadow-end'",
                (json.dumps({**json.loads(original), "equity_usd": "1265"}),),
            )
            with pytest.raises(ValueError, match="Canonical shadow evidence changed"):
                # Independent connections only see committed versions.
                db.commit()
                registry.advance("trial", "approved", **REVIEW)
            db.execute(
                "UPDATE marks SET data=? WHERE account_id='SHADOW:trial' AND mark_id='shadow-end'",
                (original,),
            )
        registry.advance("trial", "approved", **REVIEW)
        registry.advance("trial", "deployed", **REVIEW)
        assert registry.champion().version == "trial" and registry.shadow_candidates() == ()
        assert registry.automatic_rollback() is None
        at = now[0] + timedelta(minutes=1)
        control = PortfolioLedger(book)
        try:
            control.open_account("DA:historical", D(8), at)
            order = OrderRequest(
                "live-active",
                "DA:historical",
                "SPY",
                D(40),
                "market",
                at,
                D(100),
                strategy_version="runtime+trial",
            )
            control.reserve_order(order)
            control.apply_fill(order.order_id, "actual-risk-incident", D(40), D(100), at)
            control.mark("DA:historical", {"SPY": D(30)}, D(8), at + SECOND)
        finally:
            control.close()
        now[0] = at + 2 * SECOND
        rollback = registry.automatic_rollback()
        assert rollback["rolled_back"] == "trial" and rollback["active"] == "prior"
        assert registry.champion().version == "prior"
        assert registry.status()["audit"][0]["stage"] == "automatic_rollback"


def test_registry_cli_protects_keyfile_and_report(tmp_path):
    path = tmp_path / "registry.sqlite3"
    key = tmp_path / "key"
    key.write_bytes(KEY)

    def cli(*arguments):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "app.cli",
                "research-registry",
                "--database",
                str(path),
                *map(str, arguments),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    key.chmod(0o644)
    args = ("enroll-reviewer", "--reviewer", "operator", "--review-key", key)
    assert "private regular file" in cli(*args).stderr
    key.chmod(0o600)
    assert cli(*args).returncode == 0
    with Registry(path, clock=lambda: PILOT) as registry:
        register(registry, tmp_path, "trial")
    report = tmp_path / "report.json"
    assert cli("evaluate", "trial", "experiment", "--output", report).returncode == 0
    assert json.loads(report.read_text())["passed"]
    assert cli("evaluate", "trial", "experiment", "--output", report).returncode != 0
    assert (
        cli(
            "advance", "trial", "experiment", report, "--reviewer", "operator", "--review-key", key
        ).returncode
        == 0
    )
