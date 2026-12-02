from __future__ import annotations

import asyncio
import errno
import fcntl
import hashlib
import json
import logging
import os
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

LOGGER = logging.getLogger(__name__)
_BACKUP_SCHEMA = 1
_MANIFEST = "checkpoint.json"


def _sha256(path: Path) -> str:
    with path.open("rb") as reader:
        return hashlib.file_digest(reader, "sha256").hexdigest()


def _sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    except OSError as exc:
        if not path.is_dir() or exc.errno not in {errno.EINVAL, errno.ENOTSUP}:
            raise
    finally:
        os.close(descriptor)


def _at(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Backup checkpoints require an explicit timezone")
    return value.astimezone(UTC)


@contextmanager
def _snapshots(paths: tuple[Path, ...]) -> Iterator[list[sqlite3.Connection]]:
    """Pin one SQLite read snapshot per file behind a common attached-writer barrier."""
    with ExitStack() as stack:
        sources = []
        for path in paths:
            uri = f"{path.as_uri()}?mode=ro"
            sources.append(
                stack.enter_context(closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)))
            )
        with closing(sqlite3.connect(":memory:", uri=True, isolation_level=None, timeout=5)) as barrier:
            for index, path in enumerate(paths):
                barrier.execute(f"ATTACH DATABASE ? AS source_{index}", (f"{path.as_uri()}?mode=rw",))
            barrier.execute("BEGIN IMMEDIATE")
            try:
                for source in sources:
                    source.execute("BEGIN")
                    source.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()
            finally:
                barrier.rollback()
        yield sources


def _copy_snapshot(source: sqlite3.Connection, path: Path) -> dict:
    with path.open("xb"):
        pass
    path.chmod(0o600)
    with closing(sqlite3.connect(path)) as target:
        source.backup(target, pages=256)
        target.execute("PRAGMA journal_mode=DELETE").fetchone()
        if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise sqlite3.DatabaseError("Portfolio backup failed quick_check")
        if target.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.DatabaseError("Portfolio backup contains an invalid foreign key")
        schema = target.execute("PRAGMA user_version").fetchone()[0]
    _sync(path)
    return {"name": path.name, "bytes": path.stat().st_size, "sha256": _sha256(path), "user_version": schema}


def verify_backup(directory: Path) -> dict:
    manifest = json.loads((directory / _MANIFEST).read_bytes())
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != _BACKUP_SCHEMA
        or not isinstance(manifest.get("files"), list)
        or not manifest["files"]
    ):
        raise ValueError("Unrecognized portfolio checkpoint manifest")
    members = set()
    for record in manifest["files"]:
        name = record["name"]
        if name in members or Path(name).name != name or name in {_MANIFEST, ".", ".."}:
            raise ValueError("Invalid checkpoint member")
        members.add(name)
        path = directory / name
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size != record["bytes"]
            or _sha256(path) != record["sha256"]
        ):
            raise ValueError(f"Checkpoint member verification failed: {name}")
    if {path.name for path in directory.iterdir()} != members | {_MANIFEST}:
        raise ValueError("Checkpoint directory contains unexpected files")
    return manifest


def _prune(destination: Path, cutoff: datetime, latest: datetime) -> None:
    for candidate in destination.iterdir():
        if candidate.is_symlink() or not candidate.is_dir() or not (candidate / _MANIFEST).is_file():
            continue
        try:
            observed = datetime.strptime(candidate.name, "%Y-%m-%dT%H%M%S.%fZ").replace(tzinfo=UTC)
            superseded = observed.date() == latest.date() and observed < latest
            if observed >= cutoff and not superseded:
                continue
            record = verify_backup(candidate)
            if _at(datetime.fromisoformat(record["checkpoint_utc"])) != observed:
                continue
        except (OSError, ValueError, TypeError, KeyError):
            continue
        expired = destination / f".expired-{candidate.name}"
        if not expired.exists():
            candidate.rename(expired)
            shutil.rmtree(expired)


def backup_databases(
    root: Path,
    paths: tuple[Path, ...],
    now: datetime,
    keep_days: int = 14,
    *,
    on_checkpoint: Callable[[], None] | None = None,
) -> Path:
    """Publish a complete, verified SQLite group with one atomic directory rename."""
    requested = _at(now)
    if keep_days < 1 or not paths:
        raise ValueError("A nonempty backup group and positive retention are required")
    paths = tuple(sorted(path.resolve(strict=True) for path in paths))
    if any(not path.is_file() for path in paths) or len({path.name for path in paths}) != len(paths):
        raise ValueError("Backup sources must be regular files with distinct names")
    destination = root / "backups"
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination, prefix=".partial-") as temporary:
        staged = Path(temporary)
        with _snapshots(paths) as sources:
            checkpoint = datetime.now(UTC)
            if on_checkpoint is not None:
                on_checkpoint()
            files = [
                _copy_snapshot(source, staged / path.name)
                for source, path in zip(sources, paths, strict=True)
            ]
        manifest = {
            "schema": _BACKUP_SCHEMA,
            "checkpoint_utc": checkpoint.isoformat(),
            "requested_utc": requested.isoformat(),
            "files": files,
        }
        manifest_path = staged / _MANIFEST
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        manifest_path.chmod(0o600)
        _sync(manifest_path)
        verify_backup(staged)
        _sync(staged)
        published = destination / checkpoint.strftime("%Y-%m-%dT%H%M%S.%fZ")
        with (destination / ".publish.lock").open("ab") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if published.exists():
                raise FileExistsError(published)
            staged.rename(published)
            _sync(destination)
            _prune(destination, requested - timedelta(days=keep_days), checkpoint)
    return published


async def backup_checkpoint(
    checkpoint_lock: asyncio.Lock,
    root: Path,
    paths: tuple[Path, ...],
    now: datetime,
) -> Path:
    """Exclude portfolio transitions until the common read snapshots are pinned."""
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()

    def signal() -> None:
        loop.call_soon_threadsafe(ready.set)

    def worker() -> Path:
        try:
            return backup_databases(root, paths, now, on_checkpoint=signal)
        finally:
            signal()

    async with checkpoint_lock:
        task = asyncio.create_task(asyncio.to_thread(worker), name="portfolio:backup-copy")
        try:
            await ready.wait()
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def periodic(fn, interval: float, health: dict[str, str], name: str) -> None:
    delay = interval
    while True:
        try:
            await fn()
        except Exception as exc:  # noqa: BLE001
            old = health.get(name)
            health[name] = type(exc).__name__
            if old != health[name]:
                LOGGER.warning("Portfolio %s deferred (%s)", name, health[name])
            delay = max(interval, min(60, max(1, delay) * 2))
        else:
            health.pop(name, None)
            delay = interval
        await asyncio.sleep(delay)
