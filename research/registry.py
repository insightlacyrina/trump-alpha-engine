"""Versioned, simulation-only research approvals and rollback."""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

STAGES = ("registered", "experiment", "out_of_sample", "risk_review", "shadow", "approved", "deployed")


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


class Registry:
    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(path, timeout=5)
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
        """)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def audit(self, version: str, stage: str, actor: str, digest: str) -> None:
        self.db.execute("INSERT INTO registry_audit(version,stage,actor,artifact_sha256,at) VALUES (?,?,?,?,?)",
                        (version, stage, actor, digest, datetime.now(UTC).isoformat()))

    def register(self, manifest: Candidate) -> None:
        encoded = manifest.model_dump_json()
        with self.db:
            self.db.execute("INSERT INTO candidates VALUES (?,?,0)", (manifest.version, encoded))
            self.audit(manifest.version, STAGES[0], "registration", hashlib.sha256(encoded.encode()).hexdigest())

    def advance(self, version: str, stage: str, artifact: Path, *, actor: str) -> None:
        if not actor.strip() or stage not in STAGES[1:]:
            raise ValueError("A review identity and a known next stage are required")
        raw = artifact.read_bytes()
        evidence = ReviewEvidence.model_validate_json(raw)
        if evidence.version != version or evidence.stage != stage:
            raise ValueError("Evidence is for a different version or stage")
        if stage in {"risk_review", "approved", "deployed"} and evidence.actor != actor:
            raise ValueError("The review identity must match the signed-off artifact")
        digest = hashlib.sha256(raw).hexdigest()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            saved = self.db.execute("SELECT * FROM candidates WHERE version=?", (version,)).fetchone()
            if saved is None or STAGES[saved["stage"] + 1:saved["stage"] + 2] != (stage,):
                raise ValueError("Candidate must pass each gate in sequence")
            candidate = Candidate.model_validate_json(saved["manifest"])
            if evidence.dataset_sha256 != candidate.dataset_sha256:
                raise ValueError("Evidence dataset differs from the registered dataset")
            if stage == "out_of_sample" and (evidence.mode != "historical_point_in_time" or evidence.observations < 30):
                raise ValueError("Out-of-sample review requires at least 30 point-in-time observations")
            if stage in {"shadow", "approved", "deployed"} and (
                evidence.mode != "forward_paper" or evidence.observations < 20
            ):
                raise ValueError("Promotion requires forward paper evidence and at least 20 observations")
            self.db.execute("UPDATE candidates SET stage=? WHERE version=?", (saved["stage"] + 1, version))
            self.audit(version, stage, actor, digest)
            if stage == "deployed":
                self.db.execute("UPDATE champion SET previous=active,active=? WHERE id=1", (version,))

    def rollback(self, *, actor: str) -> str | None:
        if not actor.strip():
            raise ValueError("Rollback requires an operator identity")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.db.execute("SELECT * FROM champion WHERE id=1").fetchone()
            if current["active"] is None:
                raise ValueError("No active challenger")
            self.db.execute("UPDATE champion SET active=previous,previous=NULL WHERE id=1")
            self.audit(current["active"], "rolled_back", actor, "")
            return current["previous"]

    def champion(self) -> Candidate | None:
        row = self.db.execute("""
            SELECT candidates.manifest FROM candidates JOIN champion ON candidates.version=champion.active
        """).fetchone()
        return Candidate.model_validate_json(row[0]) if row else None

    def status(self) -> dict:
        active = self.champion()
        audit = [asdict(Approval(*row)) for row in self.db.execute("""
            SELECT version,stage,actor,artifact_sha256,at FROM registry_audit ORDER BY seq DESC LIMIT 100
        """)]
        return {"champion": active.model_dump(mode="json") if active else None,
                "candidates": [
                    {"version": row["version"], "stage": STAGES[row["stage"]]}
                    for row in self.db.execute("SELECT version,stage FROM candidates ORDER BY version")
                ], "audit": audit}


class ReviewEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str
    stage: str
    dataset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # The CLI stores review attestations and their checksums. It does not prove their observations true.
    mode: str
    observations: int = Field(ge=0)
    summary: str = Field(min_length=12)
    actor: str


def hypothesis_from_attribution(report: dict) -> dict:
    """Propose testable questions using recorded failures, without altering any datasets or runtime."""
    attributed = report.get("costs", {})
    return {
        "hypotheses": [
            {"question": "Does excluding wide spreads improve net returns at matched gross exposure?",
             "feature": "spread_fraction", "comparison": "validated_signal_with_spread_filter_vs_same_signal",
             "diagnostic": attributed},
            {"question": "Does a delay buffer change net alpha after latency and venue costs?",
             "feature": "execution_delay", "comparison": "matched_quote_replays",
             "diagnostic": report.get("unavailable", [])},
        ],
        "requires_locked_holdout": True, "auto_promote": False,
    }
