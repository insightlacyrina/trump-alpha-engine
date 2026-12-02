import asyncio
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime

import pytest

from portfolio import supervision

NOW = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)


def _source(path, value=1):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE state(epoch INTEGER)")
        db.execute("INSERT INTO state VALUES (?)", (value,))
    return path


def _epoch(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT epoch FROM state").fetchone()[0]


def test_common_checkpoint_pins_both_files_before_writers_continue(tmp_path):
    paths = (_source(tmp_path / "left.sqlite3"), _source(tmp_path / "right.sqlite3"))
    with closing(sqlite3.connect(paths[0])) as writer, writer:
        writer.execute("ATTACH DATABASE ? AS companion", (str(paths[1]),))

        def new_epoch():
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE main.state SET epoch=2")
            writer.execute("UPDATE companion.state SET epoch=2")
            writer.commit()

        group = supervision.backup_databases(tmp_path, paths, NOW, on_checkpoint=new_epoch)
    assert [_epoch(path) for path in paths] == [2, 2]
    assert [_epoch(group / path.name) for path in paths] == [1, 1]
    manifest = supervision.verify_backup(group)
    assert [row["name"] for row in manifest["files"]] == ["left.sqlite3", "right.sqlite3"]
    assert {path.name for path in group.iterdir()} == {"checkpoint.json", *[path.name for path in paths]}


def test_group_publication_is_atomic_and_keeps_last_good_backup(tmp_path, monkeypatch):
    paths = (_source(tmp_path / "one.sqlite3"), _source(tmp_path / "two.sqlite3"))
    first = supervision.backup_databases(tmp_path, paths, NOW)
    original = supervision._copy_snapshot

    def fails(source, path):
        if path.name == "two.sqlite3":
            raise sqlite3.DatabaseError("injected backup failure")
        return original(source, path)

    monkeypatch.setattr(supervision, "_copy_snapshot", fails)
    with pytest.raises(sqlite3.DatabaseError, match="injected"):
        supervision.backup_databases(tmp_path, paths, NOW)
    assert supervision.verify_backup(first)["files"]
    assert sorted(path.name for path in first.parent.iterdir()) == [".publish.lock", first.name]
    monkeypatch.setattr(supervision, "_copy_snapshot", original)
    second = supervision.backup_databases(tmp_path, paths, NOW)
    assert second != first and not first.exists()
    assert supervision.verify_backup(second)["files"]
    with (second / "one.sqlite3").open("ab") as damaged:
        damaged.write(b"corruption")
    with pytest.raises(ValueError, match="verification failed"):
        supervision.verify_backup(second)


def test_backup_rejects_missing_source_without_creating_it(tmp_path):
    empty = tmp_path / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        supervision.backup_databases(tmp_path, (empty,), NOW)
    assert not empty.exists()


@pytest.mark.asyncio
async def test_async_checkpoint_releases_service_barrier_before_copy(tmp_path, monkeypatch):
    paths = (_source(tmp_path / "one.sqlite3"), _source(tmp_path / "two.sqlite3"))
    lock = asyncio.Lock()
    reading = threading.Event()
    proceed = threading.Event()
    original = supervision._copy_snapshot

    def pause(source, path):
        reading.set()
        if not proceed.wait(5):
            raise TimeoutError("test did not release backup copy")
        return original(source, path)

    monkeypatch.setattr(supervision, "_copy_snapshot", pause)
    async with lock:
        task = asyncio.create_task(supervision.backup_checkpoint(lock, tmp_path, paths, NOW))
        await asyncio.sleep(0)
        assert not reading.is_set()
    assert await asyncio.to_thread(reading.wait, 5)
    try:
        async with asyncio.timeout(1):
            async with lock:
                with closing(sqlite3.connect(paths[0])) as db, db:
                    db.execute("UPDATE state SET epoch=2")
        assert not task.done()
    finally:
        proceed.set()
    group = await task
    assert _epoch(group / paths[0].name) == 1 and _epoch(paths[0]) == 2
