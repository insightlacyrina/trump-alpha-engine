"""Immutable evidence gates, attributed approvals, and simulation-only rollback."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from quant.calendar import utc
from research.governance import (
    EVALUATOR,
    GatePolicy,
    active_risk_evidence,
    artifact_digest,
    canonical,
    historical_partition,
    shadow_evidence,
)
from research.validation import Observation, locked_with_rows, validate_independence

STAGES = ("registered", "experiment", "out_of_sample", "risk_review", "shadow", "approved", "deployed")
_SHADOW_GATES = {"shadow", "approved", "deployed"}
_SHADOW_ELIGIBLE = {"risk_review", "shadow", "approved"}


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,60}$")
    hypothesis: str = Field(min_length=12, max_length=2000)
    experiment_id: str = Field(min_length=1, max_length=80)
    dataset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    calibration_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    challenger_scale: Decimal = Field(gt=0, le=1)
    min_confidence: Decimal = Field(ge=Decimal(".65"), le=Decimal(".95"))


@dataclass(frozen=True, slots=True)
class Approval:
    version: str
    stage: str
    actor: str
    artifact_sha256: str
    at: str


class ReviewEvidence(BaseModel):
    """Legacy attestation format retained for reading historical artifacts."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str
    stage: str
    dataset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    mode: str
    observations: int = Field(ge=0)
    summary: str = Field(min_length=12)
    actor: str


def load_reviewer_key(path: Path) -> bytes:
    mode = path.stat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise ValueError("Reviewer key must be a private regular file (0600)")
    with path.open("rb") as reader:
        key = reader.read(257)
    _fingerprint(key)
    return key


def _fingerprint(key: bytes | None) -> str:
    if not isinstance(key, bytes) or not 32 <= len(key) <= 256:
        raise ValueError("A private reviewer key of 32–256 bytes is required")
    return hashlib.sha256(key).hexdigest()


class Registry:
    def __init__(self, path: Path, *, clock: Callable[[], datetime] | None = None) -> None:
        self.path = Path(path).resolve()
        self.data_root = self.path.parent
        self.clock = clock or (lambda: datetime.now(UTC))
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS candidates (
                version TEXT PRIMARY KEY, manifest TEXT NOT NULL, stage INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS registry_audit (
                seq INTEGER PRIMARY KEY, version TEXT NOT NULL, stage TEXT NOT NULL,
                actor TEXT NOT NULL, artifact_sha256 TEXT NOT NULL, at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS champion (id INTEGER PRIMARY KEY CHECK(id=1), active TEXT, previous TEXT);
            INSERT OR IGNORE INTO champion VALUES (1, NULL, NULL);
            CREATE TABLE IF NOT EXISTS reviewer_authority (
                id INTEGER PRIMARY KEY CHECK(id=1), actor TEXT NOT NULL, fingerprint TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS candidate_bindings (
                version TEXT PRIMARY KEY REFERENCES candidates(version),
                dataset_path TEXT NOT NULL, split_path TEXT NOT NULL,
                policy TEXT NOT NULL, binding_sha256 TEXT NOT NULL, registered_at TEXT NOT NULL,
                shadow_from TEXT, shadow_as_of TEXT
            );
            CREATE TABLE IF NOT EXISTS verified_gates (
                version TEXT NOT NULL REFERENCES candidates(version), stage TEXT NOT NULL,
                actor TEXT NOT NULL, evaluated_at TEXT NOT NULL, report TEXT NOT NULL,
                report_sha256 TEXT NOT NULL, reviewer_proof TEXT NOT NULL,
                PRIMARY KEY (version,stage)
            );
        """)
        self.db.execute("PRAGMA foreign_keys=ON")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def now(self) -> datetime:
        return utc(self.clock())

    def audit(self, version: str, stage: str, actor: str, digest: str, *, at: datetime | None = None) -> None:
        self.db.execute(
            "INSERT INTO registry_audit(version,stage,actor,artifact_sha256,at) VALUES (?,?,?,?,?)",
            (version, stage, actor, digest, (at or self.now()).isoformat()),
        )

    def enroll_reviewer(self, actor: str, reviewer_key: bytes) -> None:
        fingerprint = _fingerprint(reviewer_key)
        if not actor.strip():
            raise ValueError("Reviewer identity is required")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM reviewer_authority WHERE id=1").fetchone()
            if row is not None:
                self._authorize(actor, reviewer_key)
                return
            self.db.execute("INSERT INTO reviewer_authority VALUES (1,?,?)", (actor, fingerprint))
            self.audit("-", "reviewer_enrolled", actor, "")

    def _authorize(self, actor: str | None, reviewer_key: bytes | None) -> None:
        row = self.db.execute("SELECT * FROM reviewer_authority WHERE id=1").fetchone()
        if row is None:
            raise ValueError("Enroll a trusted local reviewer before opening gates")
        if actor != row["actor"] or not hmac.compare_digest(row["fingerprint"], _fingerprint(reviewer_key)):
            raise ValueError("Reviewer identity or private key does not match the pinned authority")

    def register(
        self,
        manifest: Candidate,
        *,
        dataset_path: Path | None = None,
        split_path: Path | None = None,
        policy: GatePolicy | None = None,
        actor: str | None = None,
        reviewer_key: bytes | None = None,
    ) -> None:
        encoded = manifest.model_dump_json()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if dataset_path is None and split_path is None and policy is None:
                self.db.execute("INSERT INTO candidates VALUES (?,?,0)", (manifest.version, encoded))
                self.audit(
                    manifest.version,
                    "legacy_parked",
                    "registration",
                    hashlib.sha256(encoded.encode()).hexdigest(),
                )
                return
            if dataset_path is None or split_path is None or policy is None:
                raise ValueError("Preregistration requires the dataset, locked split, and review policy")
            self._authorize(actor, reviewer_key)
            dataset_path, split_path = dataset_path.resolve(strict=True), split_path.resolve(strict=True)
            registered = self.now()
            metadata, _, _ = candidate_sources(manifest, policy, dataset_path, split_path)
            if utc(metadata["as_of"]) > registered:
                raise ValueError("The pinned historical snapshot must precede preregistration")
            binding = _binding_digest(manifest, policy, dataset_path, split_path)
            self.db.execute("INSERT INTO candidates VALUES (?,?,0)", (manifest.version, encoded))
            self.db.execute(
                """
                INSERT INTO candidate_bindings(version,dataset_path,split_path,policy,binding_sha256,registered_at)
                VALUES (?,?,?,?,?,?)
                """,
                (
                    manifest.version,
                    str(dataset_path),
                    str(split_path),
                    policy.model_dump_json(),
                    binding,
                    registered.isoformat(),
                ),
            )
            self.audit(manifest.version, STAGES[0], actor, binding, at=registered)

    def _saved(self, version: str) -> sqlite3.Row:
        row = self.db.execute(
            "SELECT c.*, b.dataset_path,b.split_path,b.policy,b.binding_sha256,b.registered_at,b.shadow_from,b.shadow_as_of "
            "FROM candidates c LEFT JOIN candidate_bindings b USING(version) WHERE c.version=?",
            (version,),
        ).fetchone()
        if row is None:
            raise ValueError("No such registered candidate")
        return row

    def evaluate(self, version: str, stage: str, *, as_of: datetime | None = None) -> dict:
        if stage not in STAGES[1:]:
            raise ValueError("A known review stage is required")
        saved = self._saved(version)
        if saved["binding_sha256"] is None:
            raise ValueError("Legacy parked records have no verified preregistration")
        if STAGES.index(stage) > saved["stage"] + 1:
            raise ValueError("Candidate must pass each gate in sequence")
        candidate = Candidate.model_validate_json(saved["manifest"])
        policy = GatePolicy.model_validate_json(saved["policy"])
        source, split = Path(saved["dataset_path"]), Path(saved["split_path"])
        if _binding_digest(candidate, policy, source, split) != saved["binding_sha256"]:
            raise ValueError("Candidate parameters or preregistered policy have changed")
        metadata, partition, excluded = candidate_sources(candidate, policy, source, split)
        report = {
            "version": version,
            "stage": stage,
            "dataset_sha256": metadata["hash"],
            "split_sha256": metadata["split_sha256"],
            "binding_sha256": saved["binding_sha256"],
            "evaluator": EVALUATOR,
            "mode": metadata["mode"],
        }

        def historical(name: str, minimum: int) -> dict:
            return historical_partition(
                partition[name],
                policy,
                confidence=candidate.min_confidence,
                scale=candidate.challenger_scale,
                minimum=minimum,
            )

        if stage == "experiment":
            result = historical("training", policy.minimum_validation_clusters)
            report.update(training=result, passed=result["passed"])
        else:
            validation = historical("validation", policy.minimum_validation_clusters)
            holdout = historical("test", policy.minimum_test_clusters)
            report.update(
                validation=validation, locked_test=holdout, passed=validation["passed"] and holdout["passed"]
            )
        if stage in _SHADOW_GATES:
            if not saved["shadow_from"]:
                raise ValueError("Risk review has not started verified prospective shadow collection")
            pinned = utc(saved["shadow_as_of"]) if saved["shadow_as_of"] else None
            cutoff = utc(as_of) if as_of is not None else pinned or self.now()
            if cutoff > self.now() or (pinned is not None and cutoff != pinned):
                raise ValueError("Shadow review cutoff must be observed and match the verified shadow freeze")
            observed = shadow_evidence(
                self.data_root,
                version,
                start=utc(saved["shadow_from"]),
                as_of=cutoff,
                excluded_events=excluded,
                policy=policy,
            )
            if pinned is not None:
                old = self.db.execute(
                    "SELECT report FROM verified_gates WHERE version=? AND stage='shadow'",
                    (version,),
                ).fetchone()
                expected = json.loads(old["report"])["shadow"] if old else None
                if expected != observed:
                    raise ValueError("Canonical shadow evidence changed after verification")
            report.update(
                mode="forward_paper", shadow=observed, passed=report["passed"] and observed["passed"]
            )
        return report

    def advance(
        self,
        version: str,
        stage: str,
        artifact: Path | None = None,
        *,
        actor: str,
        reviewer_key: bytes | None = None,
        as_of: datetime | None = None,
    ) -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._authorize(actor, reviewer_key)
            saved = self._saved(version)
            if stage not in STAGES[1:] or STAGES.index(stage) != saved["stage"] + 1:
                raise ValueError("Candidate must pass each gate in sequence")
            supplied = None
            if artifact is not None:
                supplied = json.loads(artifact.read_bytes())
                if not isinstance(supplied, dict) or supplied.get("evaluator") != EVALUATOR:
                    raise ValueError("Reviewer JSON alone is not independently verified gate evidence")
                supplied_shadow = supplied.get("shadow")
                if isinstance(supplied_shadow, dict) and supplied_shadow.get("as_of"):
                    report_at = utc(supplied_shadow["as_of"])
                    if as_of is not None and utc(as_of) != report_at:
                        raise ValueError("Artifact and requested shadow cutoff differ")
                    as_of = report_at
            report = self.evaluate(version, stage, as_of=as_of)
            if supplied is not None and canonical(supplied) != canonical(report):
                raise ValueError("Gate evidence differs from independently recomputed results")
            if not report["passed"]:
                raise ValueError("Independently verified evidence failed the pinned acceptance policy")
            digest = artifact_digest(report)
            at = self.now()
            proof = hmac.new(
                reviewer_key,
                canonical({"actor": actor, "stage": stage, "evaluated_at": at, "report_sha256": digest}),
                hashlib.sha256,
            ).hexdigest()
            self.db.execute(
                "INSERT INTO verified_gates VALUES (?,?,?,?,?,?,?)",
                (version, stage, actor, at.isoformat(), canonical(report).decode(), digest, proof),
            )
            self.db.execute("UPDATE candidates SET stage=? WHERE version=?", (STAGES.index(stage), version))
            self.audit(version, stage, actor, digest, at=at)
            if stage == "risk_review":
                self.db.execute(
                    "UPDATE candidate_bindings SET shadow_from=? WHERE version=?", (at.isoformat(), version)
                )
            elif stage == "shadow":
                self.db.execute(
                    "UPDATE candidate_bindings SET shadow_as_of=? WHERE version=?",
                    (report["shadow"]["as_of"], version),
                )
            elif stage == "deployed":
                self.db.execute("UPDATE champion SET previous=active,active=? WHERE id=1", (version,))

    def shadow_candidates(self) -> tuple[Candidate, ...]:
        matches = self.db.execute(
            "SELECT c.manifest,c.stage FROM candidates c JOIN candidate_bindings b USING(version) "
            "WHERE b.shadow_from IS NOT NULL ORDER BY c.version",
        )
        return tuple(
            Candidate.model_validate_json(row["manifest"])
            for row in matches
            if STAGES[row["stage"]] in _SHADOW_ELIGIBLE
        )

    def _roll_back(
        self, current: sqlite3.Row, actor: str, stage: str, digest: str, at: datetime
    ) -> str | None:
        self.db.execute("UPDATE champion SET active=previous,previous=NULL WHERE id=1")
        self.audit(current["active"], stage, actor, digest, at=at)
        return current["previous"]

    def rollback(self, *, actor: str, reviewer_key: bytes | None = None) -> str | None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._authorize(actor, reviewer_key)
            current = self.db.execute("SELECT * FROM champion WHERE id=1").fetchone()
            if current["active"] is None:
                raise ValueError("No active challenger")
            return self._roll_back(current, actor, "rolled_back", "", self.now())

    def automatic_rollback(self, at: datetime | None = None) -> dict | None:
        at = utc(at) if at is not None else self.now()
        if at > self.now():
            raise ValueError("Automatic review cannot consume future ledger state")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.db.execute("SELECT * FROM champion WHERE id=1").fetchone()
            version = current["active"]
            if version is None:
                return None
            bound = self._saved(version)
            if not bound["policy"]:
                return None
            staged = self.db.execute(
                "SELECT evaluated_at FROM verified_gates WHERE version=? AND stage='deployed'",
                (version,),
            ).fetchone()
            if staged is None:
                return None
            policy = GatePolicy.model_validate_json(bound["policy"])
            evidence = active_risk_evidence(
                self.data_root, version, utc(staged["evaluated_at"]), at, policy.rollback_drawdown
            )
            if evidence is None:
                return None
            digest = artifact_digest(evidence)
            fallback = self._roll_back(current, "ledger_risk_guard", "automatic_rollback", digest, at)
            self.db.execute(
                "INSERT INTO verified_gates VALUES (?,?,?,?,?,?,?)",
                (
                    version,
                    "automatic_rollback",
                    "ledger_risk_guard",
                    at.isoformat(),
                    canonical(evidence).decode(),
                    digest,
                    "canonical_ledger_read",
                ),
            )
            return {
                "rolled_back": version,
                "active": fallback,
                "evidence": evidence,
                "artifact_sha256": digest,
            }

    def champion(self) -> Candidate | None:
        row = self.db.execute("""
            SELECT candidates.manifest FROM candidates JOIN champion ON candidates.version=champion.active
        """).fetchone()
        return Candidate.model_validate_json(row[0]) if row else None

    def status(self) -> dict:
        active = self.champion()
        audit = [
            asdict(Approval(*row))
            for row in self.db.execute("""
            SELECT version,stage,actor,artifact_sha256,at FROM registry_audit ORDER BY seq DESC LIMIT 100
        """)
        ]
        candidates = [
            {
                "version": row["version"],
                "stage": STAGES[row["stage"]],
                "governance": "verified_policy" if row["binding_sha256"] else "legacy_parked",
            }
            for row in self.db.execute(
                "SELECT c.version,c.stage,b.binding_sha256 FROM candidates c "
                "LEFT JOIN candidate_bindings b USING(version) ORDER BY c.version",
            )
        ]
        return {
            "champion": active.model_dump(mode="json") if active else None,
            "candidates": candidates,
            "audit": audit,
        }


def _binding_digest(candidate: Candidate, policy: GatePolicy, dataset_path: Path, split_path: Path) -> str:
    return artifact_digest(
        {
            "candidate": candidate.model_dump(mode="json"),
            "policy": policy.model_dump(mode="json"),
            "dataset_path": str(dataset_path),
            "split_path": str(split_path),
            "evaluator": EVALUATOR,
        }
    )


def candidate_sources(
    candidate: Candidate,
    policy: GatePolicy,
    dataset_path: Path,
    split_path: Path,
) -> tuple[dict, dict[str, list[Observation]], set[str]]:
    if candidate.calibration_sha256 is not None:
        raise ValueError(
            "Calibration artifacts require independent mature-outcome verification before promotion"
        )
    metadata, partition, rows = locked_with_rows(dataset_path, split_path)
    if metadata["mode"] != "historical_point_in_time":
        raise ValueError("Verified registration requires point-in-time historical observations")
    if metadata["hash"] != candidate.dataset_sha256 or metadata["split_sha256"] != policy.split_sha256:
        raise ValueError("Dataset or research ranges differ from the pinned registration")
    validation_at, test_at, cutoff = map(
        utc, (metadata["validation_at"], metadata["test_at"], metadata["as_of"])
    )
    original: dict[str, list[Observation]] = {"training": [], "validation": [], "test": []}
    for row in rows:
        if row.signal_at <= cutoff:
            phase = (
                "training"
                if row.signal_at < validation_at
                else ("validation" if row.signal_at < test_at else "test")
            )
            original[phase].append(row)
    validate_independence(original)
    excluded = {
        key
        for sample in original.values()
        for row in sample
        for key in (row.source_event_id, row.event_cluster)
    }
    return metadata, partition, excluded


def hypothesis_from_attribution(report: dict) -> dict:
    """Propose testable questions using recorded failures, without altering any datasets or runtime."""
    attributed = report.get("costs", {})
    return {
        "hypotheses": [
            {
                "question": "Does excluding wide spreads improve net returns at matched gross exposure?",
                "feature": "spread_fraction",
                "comparison": "validated_signal_with_spread_filter_vs_same_signal",
                "diagnostic": attributed,
            },
            {
                "question": "Does a delay buffer change net alpha after latency and venue costs?",
                "feature": "execution_delay",
                "comparison": "matched_quote_replays",
                "diagnostic": report.get("unavailable", []),
            },
        ],
        "requires_locked_holdout": True,
        "auto_promote": False,
    }
