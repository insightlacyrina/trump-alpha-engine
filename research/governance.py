"""Deterministic evidence evaluators for local version gates."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict, deque
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from portfolio.performance import PerformancePoint
from quant.calendar import utc
from research.validation import Observation

EVALUATOR = "sealed-event-and-observed-shadow-v1"
ZERO = Decimal(0)
ONE = Decimal(1)
BPS = Decimal(10_000)
_FORBIDDEN_SOURCES = {
    "offline_fixture",
    "historical_modern_llm",
    "historical_point_in_time",
    "fixture",
    "backtest",
}


class GatePolicy(BaseModel):
    """Reviewer-pinned acceptance policy. Fractions and basis points have separate fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    split_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    minimum_validation_clusters: int = Field(default=10, ge=10)
    minimum_test_clusters: int = Field(default=30, ge=30)
    minimum_shadow_events: int = Field(default=20, ge=20)
    minimum_historical_net: Decimal = Field(default=ZERO, ge=ZERO)
    maximum_historical_drawdown: Decimal = Field(default=Decimal(".35"), gt=ZERO, le=ONE)
    maximum_historical_cost_bps: Decimal = Field(default=Decimal(100), ge=ZERO)
    stress_cost_bps: Decimal = Field(default=Decimal(5), ge=ZERO)
    minimum_shadow_net: Decimal = Field(default=ZERO, ge=ZERO)
    maximum_shadow_drawdown: Decimal = Field(default=Decimal(".35"), gt=ZERO, le=ONE)
    maximum_shadow_cost_bps: Decimal = Field(default=Decimal(100), ge=ZERO)
    maximum_quote_age_seconds: int = Field(default=3, ge=1, le=30)
    rollback_drawdown: Decimal = Field(default=Decimal(".35"), gt=ZERO, le=ONE)


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode()


def artifact_digest(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def _number(value: object) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Evaluation figures must be finite")
    return number


def _maximum_drawdown(values, start: Decimal = ONE) -> Decimal:
    peak, drawdown = start, ZERO
    for value in values:
        peak = max(peak, value)
        if peak > ZERO:
            drawdown = max(drawdown, ONE - value / peak)
    return drawdown


def historical_partition(
    rows: list[Observation],
    policy: GatePolicy,
    *,
    confidence: Decimal,
    scale: Decimal,
    minimum: int,
) -> dict:
    selected: dict[str, list[Observation]] = defaultdict(list)
    for row in rows:
        if _number(row.confidence) >= confidence:
            selected[row.event_cluster].append(row)

    def known_at(group: list[Observation]):
        return max(row.outcome_available_at for row in group)

    limited = sorted(selected.values(), key=lambda group: (known_at(group), group[0].event_cluster))
    stressed, costs = [], []
    for group in limited:
        gross = sum((_number(row.gross_return) for row in group), ZERO) / len(group)
        actual_cost = sum((_number(row.cost_return) for row in group), ZERO) / len(group)
        stressed.append((gross - actual_cost - policy.stress_cost_bps / BPS) * scale)
        costs.append(actual_cost * scale * BPS)

    capital = ONE
    curve = []
    for net in stressed:
        if capital > ZERO:
            capital *= ONE + net
        curve.append(capital)
    mean_net = sum(stressed, ZERO) / len(stressed) if stressed else None
    mean_cost = sum(costs, ZERO) / len(costs) if costs else None
    drawdown = _maximum_drawdown(curve) if curve else None
    checks = {
        "independent_events": len(limited) >= minimum,
        "net_return_after_cost_stress": mean_net is not None and mean_net >= policy.minimum_historical_net,
        "chronological_event_curve_drawdown": drawdown is not None
        and drawdown <= policy.maximum_historical_drawdown,
        "observed_cost": mean_cost is not None and mean_cost <= policy.maximum_historical_cost_bps,
    }
    return {
        "clusters": len(limited),
        "observations": sum(len(group) for group in limited),
        "mean_net_after_stress": str(mean_net) if mean_net is not None else None,
        "mean_cost_bps": str(mean_cost) if mean_cost is not None else None,
        "event_sequence_drawdown": str(drawdown) if drawdown is not None else None,
        "checks": checks,
        "passed": all(checks.values()),
    }


def _read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    return connection


def _stamp(value: datetime) -> str:
    return utc(value).isoformat(timespec="microseconds")


def _public_url(raw: str) -> bool:
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    return bool(parts.scheme == "https" and parts.hostname and not parts.username and not parts.password)


def _actual_decision(
    row: sqlite3.Row | None,
    order: dict,
    at: datetime,
    start: datetime,
    candidate_version: str,
    excluded_events: set[str],
) -> str:
    event_id = order.get("event_id")
    if row is None:
        raise ValueError("Shadow fill does not trace to a local decision and observed event")
    decision, event_body = json.loads(row["body"]), json.loads(row["event_body"])
    event = event_body.get("execution_event") or {}
    published = utc(event.get("published_at"))
    seen, parsed, inferred = (utc(event.get(name)) for name in ("first_seen_at", "parsed_at", "inferred_at"))
    measured = datetime.fromtimestamp(row["received"], UTC)
    decided = utc(decision["decided_at"])
    cluster = str(event.get("policy_cluster_id") or event.get("event_cluster") or event_id)
    if any(event_body.get(field) in _FORBIDDEN_SOURCES for field in ("mode", "research_mode")):
        raise ValueError("Replay or fixture evidence cannot qualify as shadow execution")
    if (
        row["account_id"] != order["account_id"]
        or row["event_id"] != event_id
        or event.get("event_id") != event_id
        or decision.get("event_id") != event_id
        or decision.get("strategy_version") != candidate_version
        or decision.get("symbol") != order["symbol"]
        or decision.get("action") not in {"open_long", "open_short"}
        or not event.get("public_verified")
        or not any(map(_public_url, event.get("source_urls") or ()))
        or not published <= seen <= parsed <= inferred <= decided <= utc(order["submitted_at"]) <= at
        or inferred < start
        or measured < max(start, _event_availability(event, inferred))
        or measured > decided
    ):
        raise ValueError("Shadow execution decision does not match verified forward evidence")
    if event_id in excluded_events or cluster in excluded_events:
        raise ValueError("Shadow execution overlaps registered historical events or clusters")
    return cluster


def _event_availability(event: dict, inferred: datetime) -> datetime:
    # Inbox receipt is later than the recorded inference, independent of provider timestamps.
    return utc(event["available_at"]) if event.get("available_at") else inferred


def _quote_matches(fill: sqlite3.Row, order: dict, witness: dict, quote_age: int) -> dict:
    try:
        bid, ask = _number(witness["bid"]), _number(witness["ask"])
        at, quoted, receipt = utc(fill["at"]), utc(witness["timestamp"]), utc(witness["received_at"])
        quantity = _number(fill["quantity"])
        buy = quantity > ZERO
        quoted_ns = int(witness.get("timestamp_ns", 0))
        key_time = quoted_ns or quoted.isoformat()
        bucket = hashlib.sha256(f"{order['symbol']}|{key_time}|{buy}".encode()).hexdigest()[:28]
        suffix = hashlib.sha256(order["order_id"].encode()).hexdigest()[:24]
        displayed = int(witness["ask_size"] if buy else witness["bid_size"])
        if (
            witness["source"] != "alpaca_ws"
            or witness["feed"] not in {"iex", "sip"}
            or witness.get("realtime") is not True
            or int(witness["connection"]) < 1
            or not witness["conditions"]
            or not set(witness["conditions"]) <= {"R", " "}
            or not ZERO < bid <= ask
            or not quoted <= receipt <= at
            or at - quoted > timedelta(seconds=quote_age)
            or not _timestamp_matches(quoted_ns, quoted)
            or witness.get("ticker") != order["symbol"]
            or fill["fill_id"] != f"shadow:{bucket}:{suffix}"
            or abs(quantity) > displayed
            or quantity == ZERO
            or (buy and _number(fill["price"]) < ask)
            or (not buy and _number(fill["price"]) > bid)
        ):
            raise ValueError("Live quote evidence does not match fill")
        return {"bucket": bucket, "size": displayed}
    except (KeyError, TypeError, ArithmeticError) as exc:
        raise ValueError("Shadow fill lacks a valid inline market quote witness") from exc


def _timestamp_matches(nanoseconds: int, quoted: datetime) -> bool:
    if nanoseconds <= 0:
        return False
    origin = datetime(1970, 1, 1, tzinfo=UTC)
    elapsed = quoted - origin
    micros = (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds
    return nanoseconds // 1_000 == micros


def shadow_evidence(
    root: Path,
    version: str,
    *,
    start: datetime,
    as_of: datetime,
    excluded_events: set[str],
    policy: GatePolicy,
) -> dict:
    account_id, tag = f"SHADOW:{version}", f"shadow:{version}"
    if as_of <= start:
        raise ValueError("A prospective shadow interval is required")
    ledger_path = root / "portfolio.sqlite3"
    journal_path = root / "portfolio_events.sqlite3"
    if not ledger_path.is_file() or not journal_path.is_file():
        raise ValueError("Canonical live shadow ledger and decision journal are required")
    with closing(_read_only(ledger_path)) as ledger, closing(_read_only(journal_path)) as journal:
        account = ledger.execute("SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        if account is None or account["kind"] != "shadow" or not start <= utc(account["opened_at"]) <= as_of:
            raise ValueError("Candidate has no prospectively opened shadow account")
        rows = ledger.execute(
            """
            SELECT f.*,o.request AS order_request,o.broker_order_id,j.details
            FROM fills f JOIN orders o ON f.order_id=o.order_id AND f.account_id=o.account_id
            JOIN journal j ON f.account_id=j.account_id AND j.entry_id='fill:'||f.fill_id AND j.category='fill'
            WHERE f.account_id=? AND f.at BETWEEN ? AND ? ORDER BY f.at,f.seq
            """,
            (account_id, _stamp(start), _stamp(as_of)),
        ).fetchall()
        all_rows = ledger.execute(
            "SELECT count(*) FROM fills WHERE account_id=? AND at<=?",
            (account_id, _stamp(as_of)),
        ).fetchone()[0]
        if all_rows != len(rows):
            raise ValueError("Shadow fill journal is incomplete or predates enrollment")
        mark_rows = ledger.execute(
            "SELECT data FROM marks WHERE account_id=? AND at BETWEEN ? AND ? ORDER BY at,rowid",
            (account_id, _stamp(start), _stamp(as_of)),
        ).fetchall()
        charges = ledger.execute(
            """
            SELECT category,details FROM journal
            WHERE account_id=? AND at BETWEEN ? AND ? AND category IN ('charge','financing')
            ORDER BY at,seq
            """,
            (account_id, _stamp(start), _stamp(as_of)),
        ).fetchall()
        decisions = {
            row["id"]: row
            for row in journal.execute(
                "SELECT d.*,i.received,i.body AS event_body FROM decisions d JOIN inbox i USING(event_id) "
                "WHERE d.account_id=? AND d.at BETWEEN ? AND ?",
                (account_id, start.timestamp(), as_of.timestamp()),
            )
        }
    opened: dict[str, deque[list]] = defaultdict(deque)
    seen_events, closed_events = set(), set()
    used: dict[str, Decimal] = defaultdict(lambda: ZERO)
    costs = turnover = ZERO
    trace = []
    for fill in rows:
        at = utc(fill["at"])
        if fill["received_at"] is None or not at <= utc(fill["received_at"]) <= as_of:
            raise ValueError("Shadow fill lacks an observed receipt in the review interval")
        details = json.loads(fill["details"])
        witness = details.get("execution_witness")
        order = json.loads(fill["order_request"])
        if witness is None or fill["broker_order_id"] is not None:
            raise ValueError("Shadow fill lacks locally observed broker-feed provenance")
        quote = _quote_matches(fill, order, witness, policy.maximum_quote_age_seconds)
        units, price, mult = map(_number, (fill["quantity"], fill["price"], fill["multiplier"]))
        used[quote["bucket"]] += abs(units)
        if used[quote["bucket"]] > quote["size"]:
            raise ValueError("Shadow fills reuse more than the witnessed displayed quote size")
        lots, remaining = opened[order["symbol"]], abs(units)
        if order["strategy_version"] not in {tag, "execution-risk-v1"} or (
            order["strategy_version"] == "execution-risk-v1" and not order.get("reduce_only")
        ):
            raise ValueError("Shadow fills contain another candidate or unauthorized order version")
        if lots and lots[0][0] * units < ZERO:
            while remaining and lots:
                lot = lots[0]
                consumed = min(abs(lot[0]), remaining)
                remaining -= consumed
                lot[0] += consumed if units > ZERO else -consumed
                if not lot[0]:
                    closed_events.add(lot[1])
                    lots.popleft()
        if _number(fill["closed_quantity"]) != abs(units) - remaining:
            raise ValueError("Shadow close quantities do not reconcile")
        decision = None
        if remaining:
            if order.get("reduce_only") or order["strategy_version"] != tag:
                raise ValueError("Shadow risk close cannot open a new candidate position")
            decision = decisions.get(order["order_id"])
            cluster = _actual_decision(decision, order, at, start, tag, excluded_events)
            seen_events.add(cluster)
            lots.append([remaining if units > ZERO else -remaining, cluster])
        costs += _number(fill["commission"]) + _number(fill["slippage_usd"])
        turnover += abs(units) * price * mult
        trace.append([dict(fill), dict(decision) if decision is not None else None])

    for charge in charges:
        row = json.loads(charge["details"])
        costs += sum(
            (
                _number(row.get(field, 0))
                for field in (
                    "margin_interest_usd",
                    "borrow_fees_usd",
                    "forward_funding_usd",
                    "commissions_usd",
                )
            ),
            ZERO,
        )
    completed = closed_events - {lot[1] for lots in opened.values() for lot in lots}
    points = [
        point
        for row in mark_rows
        if (point := PerformancePoint.from_mark(json.loads(row["data"]))) is not None
    ]
    latest = points[-1] if points else None
    initial_usd, initial_cny = _number(account["initial_usd"]), _number(account["initial_cny"])
    net_usd = latest.nav_usd / initial_usd - ONE if latest else None
    net_cny = latest.nav_cny / initial_cny - ONE if latest else None
    drawdown = max(
        _maximum_drawdown((point.nav_usd for point in points), initial_usd),
        _maximum_drawdown((point.nav_cny for point in points), initial_cny),
    )
    cost_bps = max(ZERO, costs) / turnover * BPS if turnover > ZERO else None
    checks = {
        "independent_closed_events": len(completed) >= policy.minimum_shadow_events,
        "observed_equity_net": net_usd is not None and net_usd >= policy.minimum_shadow_net,
        "drawdown": bool(points) and drawdown <= policy.maximum_shadow_drawdown,
        "observed_cost": cost_bps is not None and cost_bps <= policy.maximum_shadow_cost_bps,
        "terminal_mark_after_fills": latest is not None and (not rows or latest.at > utc(rows[-1]["at"])),
    }
    return {
        "account_id": account_id,
        "strategy_version": tag,
        "from": start.isoformat(),
        "as_of": as_of.isoformat(),
        "fills": len(rows),
        "independent_events": len(seen_events),
        "closed_events": len(completed),
        "marks": len(points),
        "net_return_usd": str(net_usd) if net_usd is not None else None,
        "net_return_cny": str(net_cny) if net_cny is not None else None,
        "drawdown": str(drawdown),
        "cost_bps": str(cost_bps) if cost_bps is not None else None,
        "observed_source_sha256": artifact_digest(
            {
                "fills": trace,
                "marks": [row["data"] for row in mark_rows],
                "charges": [row["details"] for row in charges],
            }
        ),
        "checks": checks,
        "passed": all(checks.values()),
    }


def active_risk_evidence(
    root: Path,
    version: str,
    deployment: datetime,
    at: datetime,
    drawdown_stop: Decimal,
) -> dict | None:
    path = root / "portfolio.sqlite3"
    if not path.is_file():
        return None
    with closing(_read_only(path)) as ledger:
        cohort = ledger.execute(
            """
            SELECT DISTINCT f.account_id FROM fills f JOIN orders o USING(order_id)
            WHERE f.account_id LIKE 'DA:%' AND f.at BETWEEN ? AND ?
              AND f.received_at IS NOT NULL AND f.received_at<=?
              AND substr(json_extract(o.request,'$.strategy_version'), -?)=?
            ORDER BY f.account_id
            """,
            (_stamp(deployment), _stamp(at), _stamp(at), len(version) + 1, "+" + version),
        ).fetchall()
        for account in cohort:
            owner = account["account_id"]
            state = ledger.execute(
                """SELECT at,details FROM journal
                WHERE account_id=? AND category='risk_state' AND at BETWEEN ? AND ? ORDER BY at DESC,seq DESC LIMIT 1
                """,
                (owner, _stamp(deployment), _stamp(at)),
            ).fetchone()
            if state is not None and json.loads(state["details"]).get("state") in {"HALTED", "INSOLVENT"}:
                return {"account_id": owner, "reason": "verified_latched_risk_state", "state": dict(state)}
            rows = ledger.execute(
                "SELECT data FROM marks WHERE account_id=? AND at BETWEEN ? AND ? ORDER BY at,rowid",
                (owner, _stamp(deployment), _stamp(at)),
            )
            points = [
                point
                for row in rows
                if (point := PerformancePoint.from_mark(json.loads(row["data"]))) is not None
            ]
            if points:
                anchors = ledger.execute(
                    "SELECT data FROM marks WHERE account_id=? AND at<? ORDER BY at DESC,rowid DESC",
                    (owner, _stamp(deployment)),
                )
                prior = next(
                    (
                        point
                        for row in anchors
                        if (point := PerformancePoint.from_mark(json.loads(row["data"]))) is not None
                    ),
                    None,
                )
                capital = ledger.execute(
                    "SELECT opened_at,initial_cny,initial_usd FROM accounts WHERE account_id=?",
                    (owner,),
                ).fetchone()
                if prior is not None:
                    start_cny, start_usd = prior.nav_cny, prior.nav_usd
                elif capital is not None and utc(capital["opened_at"]) >= deployment:
                    start_cny, start_usd = _number(capital["initial_cny"]), _number(capital["initial_usd"])
                else:
                    start_cny, start_usd = points[0].nav_cny, points[0].nav_usd
                loss = max(
                    _maximum_drawdown((p.nav_cny for p in points), start_cny),
                    _maximum_drawdown((p.nav_usd for p in points), start_usd),
                )
                if any(min(p.nav_cny, p.nav_usd) <= ZERO for p in points) or loss >= drawdown_stop:
                    return {
                        "account_id": owner,
                        "reason": "verified_deployed_drawdown",
                        "drawdown": str(loss),
                        "observed_at": points[-1].at.isoformat(),
                    }
    return None
