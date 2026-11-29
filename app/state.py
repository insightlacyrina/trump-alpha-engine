from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from common.models import RawEvent
from llm_router.quota import quota_day


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class State:
    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA busy_timeout = 5000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, raw TEXT NOT NULL, created REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'raw', day TEXT, countable INTEGER NOT NULL DEFAULT 0,
                eligible INTEGER NOT NULL DEFAULT 0, score REAL NOT NULL DEFAULT 0,
                priority TEXT, parsed TEXT, screen TEXT, run_after REAL NOT NULL DEFAULT 0,
                admitted INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                result TEXT, failure TEXT, completed REAL
            );
            CREATE INDEX IF NOT EXISTS pending_events ON events(status, run_after, created);
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL,
                payload TEXT NOT NULL, due REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                UNIQUE(topic, key)
            );
            CREATE TABLE IF NOT EXISTS cloud_attempts (id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS analysis_cache (
                id TEXT PRIMARY KEY, result TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reviews (id TEXT PRIMARY KEY, result TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS dead_letters (
                id TEXT PRIMARY KEY, reason TEXT NOT NULL, created REAL NOT NULL
            );
        """)

    def accept(self, event: RawEvent, now: datetime) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO events(id,raw,created) VALUES (?,?,?)",
                            (event.id, event.model_dump_json(), now.timestamp()))

    def dead_letter(self, identity: str, reason: str, now: datetime) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO dead_letters VALUES (?,?,?)",
                            (identity, reason, now.timestamp()))

    def pending(self, stage: str, now: datetime) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT * FROM events WHERE status=? AND run_after<=?
            ORDER BY admitted DESC, CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 ELSE 2 END, created
            LIMIT 32""",
            (stage, now.timestamp()),
        ).fetchall()

    def screen(self, event: RawEvent, screen: dict, now: datetime, delay: int, eligible: bool) -> None:
        day, _ = quota_day(now)
        with self.db:
            self.db.execute("""
                UPDATE events SET status='screened', day=?, countable=1, eligible=?, score=?,
                priority=?, parsed=?, screen=?, run_after=?, attempts=0 WHERE id=?
            """, (day, int(eligible), screen.get("inference_value", {}).get("value_of_information", screen["score"]),
                  screen["priority"], event.model_dump_json(),
                  encode(screen), now.timestamp() + delay, event.id))
            self._enqueue("enriched.signals", event.id, {
                "id": event.id, "published_at": event.published_at.isoformat(), "title": event.title, **screen,
            })

    def finish(self, event_id: str, now: datetime, result: dict, countable: bool = False) -> None:
        day, _ = quota_day(now)
        with self.db:
            self.db.execute("""
                UPDATE events SET status='done', result=?, completed=?, attempts=0,
                day=COALESCE(day,?), countable=MAX(countable,?) WHERE id=?
            """, (encode(result), now.timestamp(), day, int(countable), event_id))
            if "strategy" in result or result.get("execution_event"):
                self._enqueue("trade.proposals", event_id, result)
            if result.get("public_evidence") and ("strategy" in result or "verification" in result):
                self._enqueue_alerts(event_id, result)

    def admit(self, now: datetime, percentage: int) -> None:
        """Rank each matured burst and preserve a hard per-Pacific-day admission ceiling."""
        with self.db:
            days = self.db.execute("""
                SELECT DISTINCT day FROM events WHERE status='screened' AND run_after<=?
            """, (now.timestamp(),)).fetchall()
            for (day,) in days:
                processed, admitted = self.db.execute(
                    "SELECT SUM(countable), SUM(admitted) FROM events WHERE day=?", (day,),
                ).fetchone()
                budget = max(0, processed * percentage // 100 - admitted)
                self.db.execute("""
                    UPDATE events SET admitted=1 WHERE id IN (
                        SELECT id FROM events WHERE status='screened' AND day=? AND run_after<=?
                        AND eligible=1 ORDER BY score DESC, CASE priority WHEN 'P0' THEN 0 ELSE 1 END,
                        created ASC LIMIT ?
                    )
                """, (day, now.timestamp(), budget))
            self.db.execute("""
                UPDATE events SET status='analysis', run_after=0
                WHERE status='screened' AND run_after<=?
            """, (now.timestamp(),))

    def failure(self, row: sqlite3.Row, reason: str, now: datetime) -> None:
        count = row["attempts"] + 1
        with self.db:
            self.db.execute("""
                UPDATE events SET attempts=?, failure=?, status=?, run_after=? WHERE id=?
            """, (count, reason, "failed" if count >= 5 else row["status"],
                  now.timestamp() + min(300, 5 * 2**count), row["id"]))

    def _enqueue_alerts(self, event_id: str, payload: dict) -> None:
        for target in ("telegram", "feishu"):
            self._enqueue(target, event_id, payload)

    def _enqueue(self, topic: str, event_id: str, payload: dict) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO outbox(topic,key,payload) VALUES (?,?,?)",
            (topic, event_id, encode(payload)),
        )

    def outgoing(self, now: datetime) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM outbox WHERE due<=? ORDER BY id LIMIT 32",
                               (now.timestamp(),)).fetchall()

    def acknowledge(self, row: sqlite3.Row, now: datetime, delivered: bool) -> None:
        with self.db:
            if delivered:
                self.db.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
            else:
                self.db.execute("UPDATE outbox SET attempts=attempts+1,due=? WHERE id=?",
                                (now.timestamp() + min(900, 5 * 2 ** min(row["attempts"], 8)), row["id"]))

    def claim_cloud_attempt(self, key: str) -> bool:
        with self.db:
            return self.db.execute("INSERT OR IGNORE INTO cloud_attempts VALUES (?)", (key,)).rowcount == 1

    def save_analysis(self, key: str, result: dict) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO analysis_cache VALUES (?,?)", (key, encode(result)))

    def analysis(self, key: str) -> dict | None:
        row = self.db.execute("SELECT result FROM analysis_cache WHERE id=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def recent(self, limit: int = 20, since: datetime | None = None) -> list[dict]:
        rows = self.db.execute("""
            SELECT id,result,completed-created AS latency_seconds FROM events
            WHERE status='done' AND completed>=? ORDER BY completed DESC LIMIT ?
        """, (since.timestamp() if since else 0, limit))
        return [{"id": row["id"], "latency_seconds": row["latency_seconds"], **json.loads(row["result"])}
                for row in rows]

    def graph_pulse_events(self, limit: int = 32) -> list[sqlite3.Row]:
        # Completed proposals remain in events after delivery removes them from the outbox.
        return self.db.execute("""
            SELECT raw, parsed, screen, result, completed-created AS latency_seconds FROM events
            WHERE status IN ('screened', 'analysis', 'done') AND (
                (json_extract(raw, '$.topic') = 'raw.policy' AND
                 (screen IS NOT NULL OR json_extract(result, '$.kind') = 'indexed'))
                OR json_type(result, '$.strategy') = 'object'
            )
            ORDER BY julianday(json_extract(raw, '$.published_at')) DESC, created DESC, id LIMIT ?
        """, (limit,)).fetchall()

    def graph_pulse_trigger_rate(self, since: datetime) -> float | None:
        total, triggered = self.db.execute("""
            SELECT count(*), count(*) FILTER (WHERE json_array_length(result, '$.strategy.trades') > 0)
            FROM events WHERE status = 'done' AND countable = 1 AND completed >= ?
        """, (since.timestamp(),)).fetchone()
        return 100 * triggered / total if total else None

    def status(self) -> dict:
        counts = dict(self.db.execute("SELECT status,COUNT(*) FROM events GROUP BY status").fetchall())
        pending_alerts = self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        dead = self.db.execute("SELECT COUNT(*) FROM dead_letters").fetchone()[0]
        rows = self.db.execute("""
            SELECT completed-created FROM events WHERE completed IS NOT NULL ORDER BY completed DESC LIMIT 200
        """).fetchall()
        samples = sorted(row[0] for row in rows)
        return {"counts": counts, "outbox_pending": pending_alerts, "dead_letters": dead,
                "p95_latency_seconds": round(samples[int(0.95 * (len(samples) - 1))], 2) if samples else None}

    def review_exists(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM reviews WHERE id=?", (key,)).fetchone() is not None

    def save_review(self, key: str, result: dict) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO reviews VALUES (?,?)", (key, encode(result)))
            self._enqueue_alerts(key, result)

    def latest_review(self) -> dict | None:
        row = self.db.execute("SELECT result FROM reviews ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None

    def close(self) -> None:
        self.db.close()
