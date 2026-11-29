import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from portfolio.ledger import PortfolioLedger

AS_OF = "2025-05-04T00:00:00Z"
START = datetime(2025, 4, 2, 20, tzinfo=UTC)


def module(*args):
    return subprocess.run(
        [sys.executable, "-m", "app.cli", *map(str, args)],
        check=False,
        capture_output=True,
        text=True,
    )


def jsonl(path, rows):
    path.write_text("".join(json.dumps(row, default=str) + "\n" for row in rows), encoding="utf-8")
    return path


def test_calibration_command_declares_mode_provenance_and_cutoff(tmp_path):
    record = {
        "prediction_id": "example",
        "score": 0.7,
        "target": "policy_implemented_30d",
        "predicted_at": START,
        "due_at": START + timedelta(days=30),
        "observed_at": START + timedelta(days=31),
        "outcome": True,
        "mode": "offline_fixture",
        "model_version": "fixture-v1",
        "provenance": {"kind": "fixture", "source_id": "synthetic-fixture"},
    }
    path = jsonl(tmp_path / "outcomes.jsonl", [record])
    result = module("research-calibrate", path, "--as-of", AS_OF, "--mode", "offline_fixture")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["target"]["horizon_seconds"] == 2_592_000
    assert report["calibration_metrics"]["mature"] == 1
    assert report["calibration"] == {"model": None, "reason": "offline_evaluation_only"}
    assert report["leverage_proposal"]["requires_review"] is True
    assert report["leverage_proposal"]["action"] == "hold"

    naive = module("research-calibrate", path, "--as-of", "2025-05-04T00:00:00")
    assert naive.returncode == 2 and "timezone offset" in naive.stderr
    del record["mode"]
    jsonl(path, [record])
    invalid = module("research-calibrate", path, "--as-of", AS_OF)
    assert invalid.returncode == 1 and "must declare mode" in invalid.stderr


def test_attribution_command_from_read_only_ledger_uses_each_opening_fx(tmp_path):
    db_path = tmp_path / "portfolio.sqlite3"
    ledger = PortfolioLedger(db_path)
    try:
        for account_id, rate, shift in (
            ("X", Decimal(8), Decimal("0.08")),
            ("cash", Decimal(4), Decimal("0.04")),
        ):
            ledger.open_account(account_id, rate, START)
            ledger.mark(account_id, {}, rate, START, "first")
            ledger.mark(account_id, {}, rate + shift, START + timedelta(days=1), "second")
        baseline = db_path.read_bytes()
        report = module(
            "research-attribute", db_path, "--input-format", "ledger", "--as-of", AS_OF, "--period", "month"
        )
        assert report.returncode == 0, report.stderr
        results = json.loads(report.stdout)["results"]
        assert [record["account_id"] for record in results] == ["X", "cash"]
        assert [Decimal(record["total_pnl_cny"]) for record in results] == [Decimal(100), Decimal(100)]
        assert all(record["calendar_closed"] for record in results)
        assert db_path.read_bytes() == baseline
    finally:
        ledger.close()


def test_attribution_selects_mark_versions_at_cutoff_and_refuses_output_overwrite(tmp_path):
    early = {
        "account_id": "X",
        "at": START,
        "equity_cny": "10000",
        "commissions_usd": "0",
    }
    next_at = START + timedelta(minutes=1)
    sample = {
        **early,
        "at": next_at,
        "equity_cny": "9990",
        "commissions_usd": "1",
    }
    correction = {**sample, "available_at": next_at + timedelta(days=2), "equity_cny": "9998"}
    path = jsonl(tmp_path / "marks.jsonl", [early, correction, sample])
    output = tmp_path / "report.json"
    arguments = [
        "research-attribute",
        path,
        "--as-of",
        next_at.isoformat(),
        "--period",
        "day",
        "--opening-fx",
        "8",
        "--output",
        output,
    ]
    report = module(*arguments)
    assert report.returncode == 0, report.stderr
    row = json.loads(output.read_text())["results"][0]
    assert Decimal(row["total_pnl_cny"]) == Decimal(-10)
    assert Decimal(row["unattributed_on_known_total_cny"]) == Decimal(-2)
    untouched = output.read_bytes()
    failed = module(*arguments)
    assert failed.returncode == 1 and output.read_bytes() == untouched
