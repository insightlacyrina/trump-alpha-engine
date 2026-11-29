from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlsplit, urlunsplit

from research.pit import Availability, PointInTimeStore, Version

from .journal import DecisionJournal
from .ledger import PortfolioLedger


def _time(value: str | datetime) -> datetime:
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if stamp.utcoffset() is None:
        raise ValueError("Portfolio archive timestamps must include a timezone")
    return stamp.astimezone(UTC)


def _json_value(value):
    if isinstance(value, datetime):
        return _time(value).isoformat()
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    raise TypeError(f"Unsupported portfolio archive value: {type(value).__name__}")


def _public_url(value: str) -> str | None:
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return None
    return urlunsplit((parts.scheme, parts.hostname, parts.path, "", ""))


class ExecutionArchive:
    """Versions of locally observed portfolio decisions and executions for point-in-time research."""

    def __init__(self, pit: PointInTimeStore, ledger: PortfolioLedger, journal: DecisionJournal):
        self.pit = pit
        self.ledger = ledger
        self.journal = journal
        self._seen: dict[tuple[str, str], Version] = {}
        self._checkpoint: tuple[int, int] | None = None
        self._deferred = False

    def _put(
        self, namespace: str, key: str, payload: dict, availability: Availability, effective: datetime
    ) -> int:
        name = "portfolio." + namespace
        identity = (name, key)
        body = json.loads(json.dumps(payload, allow_nan=False, default=_json_value))
        previous = self._seen.get(identity) or self.pit.as_of(name, key, availability.available_at)
        if previous is not None:
            self._seen[identity] = previous
            if previous.payload == body:
                return 0
            if previous.available_at >= availability.available_at:
                self._deferred = True
                return 0
        self._seen[identity] = self.pit.put_version(
            name,
            key,
            body,
            availability,
            effective_at=effective,
            supersedes=previous.version_id if previous is not None else None,
        )
        return 1

    def capture(self, now: datetime) -> dict[str, int]:
        """Run on the writer thread. Historical executions become known only when captured."""
        now = _time(now)
        revision = (self.journal.db.total_changes, self.ledger.archive_revision)
        counts = {"decisions": 0, "orders": 0, "fills": 0}
        if self._checkpoint == revision:
            return counts

        self._deferred = False
        decisions = {}
        rows = self.journal.db.execute(
            "SELECT d.*,i.received AS inbox_received FROM decisions d LEFT JOIN inbox i USING (event_id) ORDER BY d.at,d.id"
        )
        for row in rows:
            payload = json.loads(row["body"])
            links = [link for value in payload.get("source_urls", []) if (link := _public_url(value))]
            payload.update(source_urls=links, status=row["status"], detail=row["detail"])
            signal = _time(payload["decided_at"])
            release = _time(payload["published_at"])
            receipt = (
                datetime.fromtimestamp(row["inbox_received"], UTC)
                if row["inbox_received"] is not None
                else _time(payload["first_seen_at"])
            )
            if max(signal, release, receipt) > now:
                self._deferred = True
                continue
            decisions[row["id"]] = (signal, links[0] if links else None)
            availability = Availability(
                release,
                receipt,
                now,
                "portfolio_decision_journal",
                "1",
                source_url=links[0] if links else None,
                event_at=release,
                signal_at=signal,
                model_version=payload.get("strategy_version"),
            )
            counts["decisions"] += self._put("decisions", row["id"], payload, availability, signal)

        for account in self.ledger.list_open_accounts():
            orders = {order.order_id: order for order in self.ledger.orders(account.account_id)}
            for key, row in orders.items():
                receipt = row.updated_at or row.submitted_at
                if max(row.submitted_at, receipt) > now:
                    self._deferred = True
                    continue
                signal, source = decisions.get(key, (None, None))
                availability = Availability(
                    row.submitted_at,
                    receipt,
                    now,
                    "portfolio_order_ledger",
                    "1",
                    source_url=source,
                    event_at=row.submitted_at,
                    signal_at=signal,
                    order_at=row.submitted_at,
                    model_version=row.strategy_version,
                )
                counts["orders"] += self._put("orders", key, asdict(row), availability, row.submitted_at)
            for fill in self.ledger.fills(account.account_id):
                order = orders[fill.order_id]
                receipt = fill.received_at or now
                if max(fill.at, receipt, order.submitted_at) > now:
                    self._deferred = True
                    continue
                signal, source = decisions.get(fill.order_id, (None, None))
                data_source = (
                    "alpaca_paper_reconciliation"
                    if fill.fill_id.startswith("alpaca:")
                    else "shadow_realtime_fill"
                )
                availability = Availability(
                    fill.at,
                    receipt,
                    now,
                    data_source,
                    "1",
                    source_url=source,
                    event_at=fill.at,
                    signal_at=signal,
                    order_at=order.submitted_at,
                    fill_at=fill.at,
                    model_version=order.strategy_version,
                )
                payload = {
                    **asdict(fill),
                    "event_id": order.event_id,
                    "strategy_version": order.strategy_version,
                }
                key = json.dumps([account.account_id, fill.fill_id], separators=(",", ":"))
                counts["fills"] += self._put("fills", key, payload, availability, fill.at)
        if not self._deferred:
            self._checkpoint = revision
        return counts
