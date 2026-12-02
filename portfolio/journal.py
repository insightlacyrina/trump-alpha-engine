from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from portfolio.decision import Decision


class DecisionJournal:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA busy_timeout=5000;
            CREATE TABLE IF NOT EXISTS inbox (
                event_id TEXT PRIMARY KEY, received REAL NOT NULL, body TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', reason TEXT
            );
            CREATE INDEX IF NOT EXISTS inbox_pending ON inbox(state, received);
            CREATE TABLE IF NOT EXISTS decisions (
                id TEXT PRIMARY KEY, event_id TEXT NOT NULL, account_id TEXT NOT NULL, at REAL NOT NULL,
                body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'prepared', detail TEXT
            );
            CREATE INDEX IF NOT EXISTS decisions_event ON decisions(event_id, account_id);
            CREATE TABLE IF NOT EXISTS controls (name TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)

    def accept(self, key: str, body: str, now: datetime) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO inbox(event_id, received, body) VALUES (?,?,?)",
                            (key, now.timestamp(), body))

    def expire(self, now: datetime, max_age: timedelta) -> None:
        with self.db:
            self.db.execute("""
                UPDATE inbox SET state='done',reason='portfolio_queue_expired'
                WHERE state='pending' AND received < ?
            """, ((now - max_age).timestamp(),))

    def pending(self, limit: int = 32) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM inbox WHERE state='pending' ORDER BY received LIMIT ?", (limit,),
        ).fetchall()

    def finish(self, event_id: str, reason: str) -> None:
        with self.db:
            self.db.execute("UPDATE inbox SET state='done',reason=? WHERE event_id=?", (reason, event_id))

    def decision(self, key: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM decisions WHERE id=?", (key,)).fetchone()

    def prepare(self, decision: Decision) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO decisions(id,event_id,account_id,at,body) VALUES (?,?,?,?,?)",
                            (decision.id, decision.event_id, decision.account_id,
                             decision.decided_at.timestamp(), decision.model_dump_json()))

    def result(self, key: str, state: str, detail: str = "") -> None:
        with self.db:
            self.db.execute("UPDATE decisions SET status=?,detail=? WHERE id=?", (state, detail, key))

    def recent(self, limit: int = 35) -> list[dict]:
        return [{**json.loads(row["body"]), "status": row["status"], "detail": row["detail"]}
                for row in self.db.execute("SELECT * FROM decisions ORDER BY at DESC LIMIT ?", (limit,))]

    def events(self, limit: int = 25) -> list[dict]:
        result = []
        for row in self.db.execute("SELECT * FROM inbox ORDER BY received DESC LIMIT ?", (limit,)):
            try:
                payload = json.loads(row["body"])
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            event = payload.get("execution_event") or {}
            result.append({
                "event_id": row["event_id"], "title": payload.get("title", "Unknown event"),
                "state": row["state"], "reason": row["reason"], "published_at": event.get("published_at"),
                "first_seen_at": event.get("first_seen_at"), "source_urls": event.get("source_urls", []),
            })
        return result

    def policy_cluster(self, event_id: str) -> str:
        row = self.db.execute("SELECT body FROM inbox WHERE event_id=?", (event_id,)).fetchone()
        if row is not None:
            try:
                event = json.loads(row[0]).get("execution_event") or {}
                return str(event.get("policy_cluster_id") or event_id)
            except (ValueError, AttributeError):
                pass
        return event_id

    def decisions_between(self, start: datetime, end: datetime) -> list[dict]:
        return [
            {**json.loads(row["body"]), "status": row["status"], "detail": row["detail"]}
            for row in self.db.execute(
                "SELECT * FROM decisions WHERE at>=? AND at<=? ORDER BY at,id",
                (start.timestamp(), end.timestamp()),
            )
        ]

    def set(self, **controls: bool | str) -> None:
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO controls VALUES (?,?)",
                                [(key, json.dumps(value)) for key, value in controls.items()])

    def get(self, name: str, fallback=None):
        row = self.db.execute("SELECT value FROM controls WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else fallback

    def close(self) -> None:
        self.db.close()
