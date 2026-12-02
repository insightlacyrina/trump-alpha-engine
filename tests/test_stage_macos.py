import fcntl
import plistlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from deploy import stage_macos
from deploy.macos import JobState
from deploy.preflight import migration_preflight
from portfolio.journal import DecisionJournal
from portfolio.ledger import PortfolioLedger


def plist(data: Path, version: str) -> bytes:
    return plistlib.dumps({"ProgramArguments": ["python", "--data-dir", str(data)], "version": version})


class FakeAgent:
    def __init__(self, saved: bytes):
        self.running = True
        self.plist = saved
        self.calls = []

    def snapshot(self):
        return JobState(self.plist, self.running)

    def validate(self, data):
        self.calls.append("validate")
        plistlib.loads(data)

    def stop(self):
        self.calls.append("stop")
        self.running = False

    def put(self, data):
        self.calls.append("put")
        self.plist = data

    def start(self):
        self.calls.append("start")
        self.running = True

    def restore(self, old):
        self.calls.append("restore")
        self.plist, self.running = old.plist, old.loaded


def run_activation(monkeypatch, path, prepare, ready):
    original = path / "data"
    original.mkdir()
    (original / "original").write_text("prior")
    release = path / "releases" / "new"
    old = plist(original, "0.2.0")
    new = plist(original, "0.2.1")
    agent = FakeAgent(old)
    monkeypatch.setattr(stage_macos, "_port_closed", lambda *_: None)
    monkeypatch.setattr(stage_macos, "_preflight", prepare)
    monkeypatch.setattr(stage_macos, "_ready", ready)

    def activate(timeout=0.1):
        stage_macos.activate(
            agent, new, original, path / "legacy", release, "0.2.1", 8792, 1, lock_timeout=timeout
        )

    return agent, original, old, new, activate


def test_release_switch_preserves_rollback_copy(tmp_path, monkeypatch):
    def prepare(_release, clone):
        assert (clone / "original").read_text() == "prior"
        (clone / "migrated").write_text("new")

    agent, active, old, new, activate = run_activation(monkeypatch, tmp_path, prepare, lambda *_: None)
    activate()
    assert agent.running and agent.plist == new
    assert (active / "migrated").read_text() == "new"
    rollback = tmp_path / "rollback" / "new"
    assert (rollback / "original").read_text() == "prior"
    assert not (rollback / "migrated").exists()
    assert rollback.with_suffix(".plist").read_bytes() == old


def test_failed_readiness_restores_old_slot_and_job(tmp_path, monkeypatch):
    def prepare(_release, clone):
        (clone / "migrated").write_text("new")

    def ready(*_):
        raise TimeoutError("candidate startup")

    agent, active, old, _, activate = run_activation(monkeypatch, tmp_path, prepare, ready)
    with pytest.raises(TimeoutError, match="candidate startup"):
        activate()
    assert agent.running and agent.plist == old
    assert (active / "original").read_text() == "prior"
    assert not (active / "migrated").exists()
    assert (tmp_path / "failed" / "new" / "migrated").read_text() == "new"


def test_portfolio_only_writer_blocks_copy_and_restores_job(tmp_path, monkeypatch):
    def prepare(*_):
        pytest.fail("an independent portfolio writer is present")

    agent, active, old, _, activate = run_activation(monkeypatch, tmp_path, prepare, lambda *_: None)
    with (active / ".portfolio.lock").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="portfolio.lock"):
            activate(timeout=0)
    assert agent.running and agent.plist == old
    assert (active / "original").is_file()


def test_migration_failure_never_replaces_old_data(tmp_path, monkeypatch):
    def prepare(_release, clone):
        (clone / "original").write_text("migrated before failure")
        raise sqlite3.DatabaseError("migration rejected")

    agent, active, old, _, activate = run_activation(monkeypatch, tmp_path, prepare, lambda *_: None)
    with pytest.raises(sqlite3.DatabaseError, match="migration rejected"):
        activate()
    assert (active / "original").read_text() == "prior"
    assert agent.running and agent.plist == old
    assert "start" not in agent.calls


def test_real_migration_preflight_checks_both_disposable_databases(tmp_path):
    with (
        closing(PortfolioLedger(tmp_path / "portfolio.sqlite3")),
        closing(DecisionJournal(tmp_path / "portfolio_events.sqlite3")) as journal,
    ):
        journal.set(test_data="kept")
    migration_preflight(tmp_path)
    with closing(DecisionJournal(tmp_path / "portfolio_events.sqlite3")) as journal:
        assert journal.get("test_data") == "kept"
    (tmp_path / "portfolio.sqlite3").write_bytes(b"bad database")
    with pytest.raises(sqlite3.DatabaseError):
        migration_preflight(tmp_path)
