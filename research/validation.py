from __future__ import annotations

import hashlib
import json
import math
import os
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import combinations, groupby
from pathlib import Path
from statistics import mean, median
from tempfile import TemporaryDirectory

from quant.calendar import utc

MODES = {"historical_point_in_time", "historical_modern_llm", "offline_fixture", "forward_paper"}
_SPLIT_SCHEMA = 2


@dataclass(frozen=True, slots=True)
class Observation:
    identity: str
    signal_at: datetime
    available_at: datetime
    outcome_at: datetime
    confidence: float
    net_return: float
    regime: str = "unknown"
    outcome_available_at: datetime | None = None
    source_event_id: str | None = None
    event_cluster: str | None = None
    gross_return: float | None = None
    cost_return: float | None = None

    def __post_init__(self) -> None:
        for name in ("signal_at", "available_at", "outcome_at"):
            object.__setattr__(self, name, utc(getattr(self, name)))
        known = utc(self.outcome_available_at) if self.outcome_available_at is not None else self.outcome_at
        object.__setattr__(self, "outcome_available_at", known)
        if not self.identity or not self.available_at <= self.signal_at <= self.outcome_at <= known:
            raise ValueError("Observation violates point-in-time ordering")
        if not math.isfinite(self.net_return) or not 0 <= self.confidence <= 1:
            raise ValueError("Invalid return or confidence")
        if (self.gross_return is not None or self.cost_return is not None) and (
            self.gross_return is None
            or self.cost_return is None
            or not math.isfinite(self.gross_return)
            or not math.isfinite(self.cost_return)
            or self.cost_return < 0
            or not math.isclose(self.net_return, self.gross_return - self.cost_return, abs_tol=1e-9)
        ):
            raise ValueError("Net outcomes must reconcile to the observed gross return and costs")

    @classmethod
    def from_row(cls, row: dict, *, require_label_availability: bool = False) -> Observation:
        if require_label_availability and not row.get("outcome_available_at"):
            raise ValueError("Non-fixture observations require outcome_available_at")
        return cls(
            str(row["id"]),
            utc(row["signal_at"]),
            utc(row["available_at"]),
            utc(row["outcome_at"]),
            float(row["confidence"]),
            float(row["net_return"]),
            str(row.get("regime", "unknown")),
            utc(row["outcome_available_at"]) if row.get("outcome_available_at") is not None else None,
            str(row["source_event_id"]) if row.get("source_event_id") else None,
            str(row["event_cluster"]) if row.get("event_cluster") else None,
            float(row["gross_return"]) if row.get("gross_return") is not None else None,
            float(row["cost_return"]) if row.get("cost_return") is not None else None,
        )


def dataset(path: Path) -> tuple[dict, list[Observation]]:
    raw = path.read_bytes()
    data = json.loads(raw)
    mode = data["mode"]
    if mode not in MODES or not data.get("data_version"):
        raise ValueError("Dataset must declare provenance and research mode")
    rows = [
        Observation.from_row(row, require_label_availability=mode != "offline_fixture")
        for row in data["observations"]
    ]
    if not rows or len({row.identity for row in rows}) != len(rows):
        raise ValueError("Dataset requires uniquely identified observations")
    return {
        "hash": hashlib.sha256(raw).hexdigest(),
        "mode": mode,
        "data_version": data["data_version"],
    }, sorted(rows, key=lambda row: (row.signal_at, row.identity))


def _split(
    rows: list[Observation],
    validation_start: datetime,
    test_start: datetime,
    as_of: datetime,
) -> dict[str, list[Observation]]:
    if not rows[0].signal_at < validation_start < test_start <= as_of:
        raise ValueError("Training, validation, and locked test require ordered time windows")
    split = {
        "training": [
            row
            for row in rows
            if row.signal_at < validation_start and row.outcome_available_at < validation_start
        ],
        "validation": [
            row
            for row in rows
            if validation_start <= row.signal_at < test_start and row.outcome_available_at < test_start
        ],
        "test": [row for row in rows if row.signal_at >= test_start and row.outcome_available_at <= as_of],
    }
    if not all(split.values()):
        raise ValueError("Each split requires a mature observation before its evaluation cutoff")
    return split


def _split_digest(manifest: dict) -> str:
    body = {key: value for key, value in manifest.items() if key != "split_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def seal(
    path: Path,
    split_file: Path,
    validation_at: datetime,
    test_at: datetime,
    *,
    as_of: datetime | None = None,
) -> dict:
    metadata, rows = dataset(path)
    validation_at, test_at = utc(validation_at), utc(test_at)
    cutoff = utc(as_of) if as_of is not None else max(row.outcome_available_at for row in rows)
    split = _split(rows, validation_at, test_at, cutoff)
    manifest = {
        **metadata,
        "split_schema": _SPLIT_SCHEMA,
        "validation_at": validation_at.isoformat(),
        "test_at": test_at.isoformat(),
        "as_of": cutoff.isoformat(),
        "sizes": {name: len(sample) for name, sample in split.items()},
    }
    manifest["split_sha256"] = _split_digest(manifest)
    with TemporaryDirectory(dir=split_file.parent, prefix=".split-") as directory:
        temporary = Path(directory) / "manifest.json"
        temporary.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.link(temporary, split_file)
    return manifest


def locked_with_rows(
    path: Path,
    split_file: Path,
) -> tuple[dict, dict[str, list[Observation]], list[Observation]]:
    meta, rows = dataset(path)
    manifest = json.loads(split_file.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("split_schema") != _SPLIT_SCHEMA:
        raise ValueError("Unsupported locked split manifest schema")
    if manifest.get("split_sha256") != _split_digest(manifest):
        raise ValueError("Locked split manifest has changed")
    if any(meta[key] != manifest.get(key) for key in meta):
        raise ValueError("Locked test dataset has changed")
    validation_start, test_start = utc(manifest["validation_at"]), utc(manifest["test_at"])
    partition = _split(rows, validation_start, test_start, utc(manifest["as_of"]))
    if {name: len(sample) for name, sample in partition.items()} != manifest["sizes"]:
        raise ValueError("Locked split membership differs from the manifest")
    return manifest, partition, rows


def locked(path: Path, split_file: Path) -> tuple[dict, dict[str, list[Observation]]]:
    manifest, partition, _ = locked_with_rows(path, split_file)
    return manifest, partition


def validate_independence(partitions: dict[str, list[Observation]]) -> None:
    """Guard the original source event and its cluster across all frozen partitions."""
    events: dict[str, str] = {}
    clusters: dict[str, str] = {}
    for phase, observations in partitions.items():
        for row in observations:
            if (
                not row.source_event_id
                or not row.event_cluster
                or row.gross_return is None
                or row.cost_return is None
            ):
                raise ValueError(
                    "Governance observations require original event, cluster, gross return and costs"
                )
            if events.setdefault(row.source_event_id, phase) != phase:
                raise ValueError("A source event overlaps frozen research partitions")
            if clusters.setdefault(row.event_cluster, phase) != phase:
                raise ValueError("A source event cluster overlaps frozen research partitions")


def purged_folds(
    rows: list[Observation],
    folds: int = 5,
    embargo: timedelta = timedelta(days=1),
    *,
    symmetric_diagnostic: bool = False,
):
    """Use prior labels only unless explicitly running a symmetric offline diagnostic."""
    if not 2 <= folds <= len(rows) or embargo < timedelta(0):
        raise ValueError("Invalid validation folds or embargo")
    ordered = sorted(rows, key=lambda row: (row.signal_at, row.identity))
    groups = [list(group) for _, group in groupby(ordered, key=lambda row: row.signal_at)]
    folds = min(folds, len(groups))
    if folds < 2:
        return
    for number in range(folds):
        group_start = number * len(groups) // folds
        group_end = (number + 1) * len(groups) // folds
        test = [row for group in groups[group_start:group_end] for row in group]
        start = test[0].signal_at
        end = max(row.outcome_available_at for row in test)
        test_ids = {row.identity for row in test}
        train = [
            row
            for row in ordered
            if row.identity not in test_ids
            and (
                row.outcome_available_at < start - embargo
                or (symmetric_diagnostic and row.signal_at > end + embargo)
            )
        ]
        yield train, test


def walk_forward(
    rows: list[Observation],
    train: timedelta,
    test: timedelta,
    embargo: timedelta = timedelta(0),
    *,
    as_of: datetime | None = None,
):
    if min(train, test) <= timedelta(0) or embargo < timedelta(0):
        raise ValueError("Walk-forward windows must be positive")
    if not rows:
        return
    cutoff = utc(as_of) if as_of is not None else max(row.outcome_available_at for row in rows)
    ordered = sorted(
        (row for row in rows if row.outcome_available_at <= cutoff),
        key=lambda row: (row.signal_at, row.identity),
    )
    if not ordered:
        return
    cursor = min(row.signal_at for row in rows) + train
    last = ordered[-1].signal_at
    while cursor <= last:
        end = cursor + test
        training = [
            row
            for row in ordered
            if cursor - train <= row.signal_at and row.outcome_available_at < cursor - embargo
        ]
        testing = [row for row in ordered if cursor <= row.signal_at < end]
        if training and testing:
            yield training, testing
        cursor = end


def block_ci(
    values: list[float], *, block_size: int = 5, seed: int = 207, draws: int = 1000
) -> tuple[float, float] | None:
    if min(block_size, draws) < 1 or not all(math.isfinite(value) for value in values):
        raise ValueError("Bootstrap parameters must be positive")
    if len(values) < max(10, block_size * 3):
        return None
    rng = random.Random(seed)
    starts = tuple(range(len(values) - block_size + 1))
    estimates = []
    for _ in range(draws):
        sampled = []
        while len(sampled) < len(values):
            start = rng.choice(starts)
            sampled.extend(values[start : start + block_size])
        estimates.append(mean(sampled[: len(values)]))
    estimates.sort()
    return estimates[int(0.025 * (draws - 1))], estimates[int(0.975 * (draws - 1))]


def parameter_grid(
    training: list[Observation], thresholds: tuple[float, ...], *, minimum: int = 10
) -> list[dict]:
    if minimum < 1 or any(not 0 <= threshold <= 1 for threshold in thresholds):
        raise ValueError("Thresholds must be probabilities and minimum sample size positive")
    ordered = sorted(training, key=lambda row: (row.signal_at, row.identity))
    result = []
    for threshold in thresholds:
        outcomes = [row.net_return for row in ordered if row.confidence >= threshold]
        result.append(
            {
                "threshold": threshold,
                "count": len(outcomes),
                "mean_net": mean(outcomes) if outcomes else None,
                "eligible": len(outcomes) >= minimum,
                "ci95": block_ci(outcomes),
            }
        )
    return result


def matched_trials(
    rows: list[Observation], threshold: float, *, costs: tuple[float, ...], latency_seconds: int
) -> dict:
    if (
        not 0 <= threshold <= 1
        or latency_seconds < 0
        or any(not math.isfinite(cost) or cost < 0 for cost in costs)
    ):
        raise ValueError("Invalid evaluation threshold, latency, or stress costs")
    selected = sorted(
        (row for row in rows if row.confidence >= threshold),
        key=lambda row: (row.signal_at, row.identity),
    )
    by_regime = {}
    for row in selected:
        by_regime.setdefault(row.regime, []).append(row.net_return)
    return {
        "n": len(selected),
        "mean_net_return": mean(row.net_return for row in selected) if selected else None,
        "regimes": {
            name: {"n": len(values), "mean_net": mean(values), "ci95": block_ci(values)}
            for name, values in by_regime.items()
        },
        "additional_cost_stress": [
            {
                "cost_fraction": cost,
                "mean_net_after_cost": mean(row.net_return - cost for row in selected) if selected else None,
            }
            for cost in costs
        ],
        "latency_seconds": latency_seconds,
        "latency_status": "requires_quote_replay" if latency_seconds else "as_recorded",
    }


def overfit_rate(returns: list[list[float]], partitions: int = 6) -> dict:
    """CSCV compares the in-sample winner's out-of-sample rank against the median."""
    if len(returns) < 2 or partitions < 4 or partitions > 12 or partitions % 2:
        raise ValueError("Require paired candidates and 4–12 even partitions")
    if any(not math.isfinite(value) for series in returns for value in series):
        raise ValueError("Candidate returns must be finite")
    length = len(returns[0])
    if len({len(series) for series in returns}) != 1 or length < partitions * 3:
        return {"status": "insufficient_matched_observations", "pbo": None}
    cuts = [range(i * length // partitions, (i + 1) * length // partitions) for i in range(partitions)]
    failures = paths = 0
    for train in combinations(range(partitions), partitions // 2):
        held = [part for part in range(partitions) if part not in train]
        in_sample = [mean(series[j] for group in train for j in cuts[group]) for series in returns]
        out = [mean(series[j] for group in held for j in cuts[group]) for series in returns]
        top = max(in_sample)
        winners = [i for i, value in enumerate(in_sample) if value == top]
        failures += sum(out[i] < median(out) for i in winners)
        paths += len(winners)
    return {"status": "sample_estimate", "pbo": failures / paths if paths else None, "paths": paths}
