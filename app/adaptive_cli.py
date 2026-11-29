"""Offline operational commands for forward calibration and P&L attribution."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from research.adaptive import (
    TARGET,
    TARGETS,
    CalibrationModel,
    Outcome,
    OutcomeEvidence,
    detect_drift,
    evaluate_calibration,
    propose_leverage,
    score_predictions,
)
from research.attribution import AttributionSample, attribute, samples_from_marks


def _timestamp(value: str | datetime) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime) or parsed.utcoffset() is None:
        raise ValueError("A timestamp must include an ISO 8601 timezone offset")
    return parsed.astimezone(UTC)


def _time_argument(value: str) -> datetime:
    try:
        return _timestamp(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _json_rows(path: Path) -> Iterator[tuple[int, dict]]:
    with path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line, parse_float=Decimal)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_no}: Invalid JSON object") from exc
            if not isinstance(row, dict):
                raise TypeError(f"{path}:{line_no}: Each line must contain one JSON object")
            yield line_no, row


def _time_fields(row: Mapping[str, Any], *names: str) -> dict:
    result = dict(row)
    for name in names:
        if result.get(name) is not None:
            result[name] = _timestamp(result[name])
    return result


def _outcomes(path: Path) -> Iterator[Outcome]:
    for line, value in _json_rows(path):
        try:
            if not value.get("mode") or not value.get("model_version"):
                raise ValueError("Each outcome must declare mode and model_version")
            row = _time_fields(value, "predicted_at", "due_at", "observed_at", "available_at")
            evidence = row.get("provenance")
            if evidence is not None:
                if not isinstance(evidence, dict):
                    raise ValueError("Outcome provenance must be a JSON object")
                row["provenance"] = OutcomeEvidence(**_time_fields(evidence, "event_at", "verified_through"))
            yield Outcome(**row)
        except (TypeError, ValueError, ArithmeticError) as exc:
            raise ValueError(f"{path}:{line}: Invalid outcome observation ({exc})") from exc


def _previous(path: Path | None) -> CalibrationModel | None:
    if path is None:
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(value, dict) and "calibration" in value:
        result = value["calibration"]
        value = result.get("model") if isinstance(result, dict) else None
    if not isinstance(value, dict):
        raise TypeError("Incumbent file has no trained calibration model")
    return CalibrationModel(**_time_fields(value, "fitted_at", "training_cutoff"))


def calibration_report(args: argparse.Namespace) -> dict:
    rows = list(_outcomes(args.input))
    common = {"target": args.target, "mode": args.mode, "model_version": args.model_version}
    scored = score_predictions(rows, args.as_of, bins=args.bins, **common)
    drift = detect_drift(rows, args.as_of, **common)
    if args.mode == "forward":
        calibration = asdict(
            evaluate_calibration(
                rows,
                args.as_of,
                target=args.target,
                model_version=args.model_version,
                previous=_previous(args.previous),
            )
        )
    elif args.previous:
        raise ValueError("Incumbent models apply only to forward calibration")
    else:
        calibration = {"model": None, "reason": "offline_evaluation_only"}
    return {
        "target": {
            "id": args.target,
            "horizon_seconds": int(TARGETS[args.target].horizon.total_seconds()),
            "definition": TARGETS[args.target].definition,
        },
        "calibration_metrics": asdict(scored),
        "calibration": calibration,
        "drift": asdict(drift),
        "leverage_proposal": asdict(
            propose_leverage(
                scored,
                drift,
                current_intraday=args.intraday,
                current_overnight=args.overnight,
            )
        ),
    }


def _as_of_marks(rows: Iterator[dict], at: datetime, account_id: str | None) -> list[dict]:
    selected: dict[tuple[str | None, datetime], dict] = {}
    for value in rows:
        row = _time_fields(value, "at", "available_at")
        cutoff = row.get("available_at") or row.get("at")
        if cutoff is None or row.get("at") is None:
            raise ValueError("Every mark requires an at timestamp")
        if cutoff < row["at"]:
            raise ValueError("A mark cannot be observed before it is measured")
        owner = row.get("account_id")
        if cutoff > at or (account_id is not None and owner != account_id):
            continue
        row["available_at"] = cutoff
        key = owner, row["at"]
        prior = selected.get(key)
        if prior is None or prior["available_at"] < cutoff:
            selected[key] = row
        elif prior["available_at"] == cutoff and prior != row:
            raise ValueError("Conflicting marks share a timestamp and availability time")
    return list(selected.values())


def _ledger_marks(
    path: Path,
    at: datetime,
    account_id: str | None,
) -> Iterator[tuple[Decimal, list[dict]]]:
    uri = f"{path.absolute().as_uri()}?mode=ro"
    cutoff = at.isoformat(timespec="microseconds")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        accounts = db.execute(
            "SELECT account_id,initial_fx_cny_per_usd FROM accounts "
            "WHERE opened_at<=? AND (? IS NULL OR account_id=?) ORDER BY account_id",
            (cutoff, account_id, account_id),
        ).fetchall()
        for owner, opening_rate in accounts:
            rows = db.execute(
                "SELECT data FROM marks WHERE account_id=? AND at<=? ORDER BY at,rowid",
                (owner, cutoff),
            )
            yield Decimal(opening_rate), _as_of_marks((json.loads(row[0]) for row in rows), at, owner)


def attribution_report(args: argparse.Namespace) -> dict:
    if args.input_format != "marks" and args.opening_fx is not None:
        raise ValueError("--opening-fx is only needed for JSONL marks")
    if args.input_format == "marks":
        if args.opening_fx is None:
            raise ValueError("JSONL marks require --opening-fx")
        marks = _as_of_marks((row for _, row in _json_rows(args.input)), args.as_of, args.account_id)
        rows = samples_from_marks(marks, args.opening_fx, slippage_observed=args.include_observed_slippage)
    elif args.input_format == "ledger":
        rows = [
            sample
            for opening_rate, marks in _ledger_marks(args.input, args.as_of, args.account_id)
            for sample in samples_from_marks(
                marks,
                opening_rate,
                slippage_observed=args.include_observed_slippage,
            )
        ]
    else:
        rows = [
            AttributionSample(**_time_fields(row, "at", "available_at")) for _, row in _json_rows(args.input)
        ]
    periods = attribute(rows, args.as_of, period=args.period, account_id=args.account_id)
    return {"as_of": args.as_of, "period": args.period, "results": [asdict(period) for period in periods]}


def _report(args: argparse.Namespace) -> None:
    try:
        result = args.adaptive_report(args)
        body = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False, default=str)
        if args.output is not None:
            with args.output.open("x", encoding="utf-8") as writer:
                writer.write(body + "\n")
        else:
            print(body)
    except (OSError, sqlite3.Error, TypeError, ValueError, ArithmeticError) as exc:
        raise SystemExit(f"Research input error: {exc}") from exc


def register_adaptive_commands(subparsers) -> None:
    calibration = subparsers.add_parser(
        "research-calibrate", help="Score mature outcomes and propose calibration"
    )
    calibration.add_argument("input", type=Path, help="Outcome observations in JSONL")
    calibration.add_argument("--as-of", required=True, type=_time_argument, help="Explicit ISO 8601 cutoff")
    calibration.add_argument("--target", choices=tuple(TARGETS), default=TARGET)
    calibration.add_argument(
        "--mode", choices=("forward", "offline_fixture", "offline_historical"), default="forward"
    )
    calibration.add_argument("--model-version")
    calibration.add_argument("--bins", type=int, default=10)
    calibration.add_argument("--previous", type=Path, help="Previous reviewed CalibrationModel JSON")
    calibration.add_argument("--intraday", type=float, default=4.0, help="Current shadow intraday limit")
    calibration.add_argument("--overnight", type=float, default=2.0, help="Current shadow overnight limit")
    calibration.add_argument("--output", type=Path, help="Exclusive new report path")
    calibration.set_defaults(adaptive_handler=_report, adaptive_report=calibration_report)

    attribution = subparsers.add_parser(
        "research-attribute", help="Explain observed CNY P&L and unresolved components"
    )
    attribution.add_argument(
        "input", type=Path, help="Marks/samples in JSONL or a read-only portfolio SQLite path"
    )
    attribution.add_argument("--as-of", required=True, type=_time_argument, help="Explicit ISO 8601 cutoff")
    attribution.add_argument("--input-format", choices=("marks", "samples", "ledger"), default="marks")
    attribution.add_argument("--opening-fx", type=Decimal, help="Opening USD/CNY rate for marks JSONL")
    attribution.add_argument("--account-id")
    attribution.add_argument("--period", choices=("day", "week", "month"), default="day")
    attribution.add_argument("--include-observed-slippage", action="store_true")
    attribution.add_argument("--output", type=Path, help="Exclusive new report path")
    attribution.set_defaults(adaptive_handler=_report, adaptive_report=attribution_report)


def main() -> None:
    parser = argparse.ArgumentParser(prog="trump-alpha-engine")
    register_adaptive_commands(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args()
    args.adaptive_handler(args)


if __name__ == "__main__":
    main()
