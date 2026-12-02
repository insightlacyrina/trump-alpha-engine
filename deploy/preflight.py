"""Check a release and rehearse migrations against a disposable runtime copy."""

from __future__ import annotations

import argparse
import importlib.metadata
import re
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path

_SQLITE_MIN = (3, 38, 0)


def release_preflight(root: Path) -> str:
    if sqlite3.sqlite_version_info < _SQLITE_MIN:
        raise RuntimeError(f"SQLite 3.38+ is required; got {sqlite3.sqlite_version}")
    import app.cli  # noqa: F401

    expected = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if importlib.metadata.version("trump-alpha-engine") != expected:
        raise RuntimeError("Installed Python distribution does not match the staged release")
    static = root / "app" / "static" / "dist"
    html = (static / "index.html").read_text(encoding="utf-8")
    files = re.findall(r'\b(?:src|href)="/assets/(assets/[A-Za-z0-9_.-]+)"', html)
    if not files or not any(name.endswith(".js") for name in files):
        raise RuntimeError("Staged application has no built dashboard bundle")
    if any(not (static / name).is_file() for name in files):
        raise RuntimeError("Staged dashboard references absent static assets")
    return expected


def _check_sqlite(path: Path, *, before: bool) -> None:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=5)) as database:
        if database.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise sqlite3.DatabaseError(f"{path.name} failed SQLite quick_check")
        if database.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.DatabaseError(f"{path.name} contains invalid foreign keys")
        if not before:
            result = database.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if result[0]:
                raise sqlite3.DatabaseError(f"{path.name} could not checkpoint after migration")


def migration_preflight(data: Path) -> None:
    from portfolio.journal import DecisionJournal
    from portfolio.ledger import PortfolioLedger

    data = data.resolve(strict=True)
    for file, migrate in (
        ("portfolio.sqlite3", PortfolioLedger),
        ("portfolio_events.sqlite3", DecisionJournal),
    ):
        path = data / file
        if path.exists():
            _check_sqlite(path, before=True)
            with closing(migrate(path)):
                pass
            _check_sqlite(path, before=False)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--migration-copy", type=Path)
    args = parser.parse_args()
    print(release_preflight(args.root))
    if args.migration_copy is not None:
        migration_preflight(args.migration_copy)


if __name__ == "__main__":
    main()
