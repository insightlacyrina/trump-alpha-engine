"""Private portfolio accounting observations. These inputs never enter the cloud router."""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile

from common.models import Review
from portfolio.types import ZERO
from quant.calendar import utc
from research.attribution import attribute, samples_from_marks


def _measured_delta(previous, current, field):
    return getattr(current, field) - getattr(previous, field) if previous is not None and current is not None else None


def session_report(portfolio, start: datetime, close: datetime, *, historical: dict, quality: dict) -> dict:
    decisions = portfolio.journal.decisions_between(start, close)
    accounts = []
    previous_close = portfolio.clock.previous_close(close)
    by_id = {value["id"]: value for value in decisions}
    for account in portfolio.ledger.accounts():
        ledger = portfolio.ledger
        marks = ledger.net_worth_history(account.account_id, start=start, end=close)
        marks = [mark for mark in marks if not mark.missing_symbols]
        previous = ledger.latest_mark(account.account_id, as_of=previous_close)
        current = marks[-1] if marks else None
        if current is not None and current.at < close - timedelta(minutes=5):
            current = None
        if previous and (previous.missing_symbols or previous.at < previous_close - timedelta(minutes=5)):
            previous = None
        coherent = [previous, *marks] if previous is not None and current is not None else []
        attribution = attribute(samples_from_marks(coherent, account.initial_fx_cny_per_usd), close)
        orders = [order for order in ledger.orders(account.account_id) if start <= order.submitted_at <= close]
        fills = [fill for fill in ledger.fills(account.account_id)
                 if start <= fill.at <= close and (fill.received_at or fill.at) <= close]
        risks = [
            item.details.get("reason", item.details.get("state"))
            for category in ("risk_event", "risk_state")
            for item in ledger.journal(account.account_id, category=category, limit=300)
            if start <= item.at <= close
        ]
        own = [item for item in decisions if item["account_id"] == account.account_id]
        latency = [(fill.at - utc(by_id[fill.order_id]["decided_at"])).total_seconds()
                   for fill in fills if fill.order_id in by_id and utc(by_id[fill.order_id]["decided_at"]) <= fill.at]
        infer_lags = [(utc(item["inferred_at"]) - utc(item["first_seen_at"])).total_seconds() for item in own
                      if item.get("inferred_at") and item.get("first_seen_at")]
        accounts.append({
            "account_id": account.account_id, "return_cny": (
                current.equity_cny / previous.equity_cny - 1 if current and previous and previous.equity_cny > 0 else None
            ),
            "valuation_status": "complete" if current and previous else "missing_prior_close" if current else "missing_close",
            "nav_change_cny": _measured_delta(previous, current, "equity_cny"),
            "realized_usd": _measured_delta(previous, current, "realized_pnl_usd"),
            "unrealized_usd": _measured_delta(previous, current, "unrealized_pnl_usd"),
            "commission_usd": _measured_delta(previous, current, "commissions_usd"),
            "margin_interest_usd": _measured_delta(previous, current, "margin_interest_usd"),
            "borrow_usd": _measured_delta(previous, current, "borrow_fees_usd"),
            "gross_exposure_usd": current.gross_exposure_usd if current else None,
            "leverage": current.gross_exposure_usd / current.equity_usd if current and current.equity_usd > ZERO else None,
            "decisions": len(own), "orders": len(orders), "fills": len(fills),
            "unfilled_reasons": dict(Counter(
                order.status_reason or order.status for order in orders if order.status != "filled"
            ) + Counter(item["detail"] or item["status"] for item in own if item["status"] == "skipped")),
            "inference_delay_median_seconds": median(infer_lags) if infer_lags else None,
            "fill_delay_median_seconds": median(latency) if latency else None,
            "accounting_attribution": [asdict(item) for item in attribution if item.start <= close < item.end],
            "risk_events": dict(Counter(event for event in risks if event)),
        })
    baseline = next((item["return_cny"] for item in accounts if item["account_id"] == "D:" + portfolio.version), None)
    for item in accounts:
        item["relative_to_spy_cny"] = item["return_cny"] - baseline if item["return_cny"] is not None and baseline is not None else None
    return {
        "scope": "forward_paper_local_accounting", "from": start, "as_of": close,
        "accounts": accounts, "signals": len({item["event_id"] for item in decisions}),
        "historical_event_study": historical, "feed_quality": quality,
        "prediction_error": None, "prediction_error_status": "awaiting_linked_mature_outcomes",
        "causal_attribution": "unverified",
    }


async def write_private_review(
    destination: Path, portfolio, router, start: datetime, close: datetime, *, historical: dict, quality: dict,
) -> None:
    if destination.exists():
        return
    report = session_report(portfolio, start, close, historical=historical, quality=quality)
    # Group to avoid passing account identifiers, balance or holdings to the model context.
    summary = {
        "number_of_books": len(report["accounts"]), "signals": report["signals"],
        "orders": sum(row["orders"] for row in report["accounts"]),
        "fills": sum(row["fills"] for row in report["accounts"]),
        "missing_close": sum(row["valuation_status"] == "missing_close" for row in report["accounts"]),
        "risk_events": dict(sum((Counter(row["risk_events"]) for row in report["accounts"]), Counter())),
        "loss_books": sum(row["return_cny"] is not None and row["return_cny"] < 0 for row in report["accounts"]),
        "by_strategy": [
            {key: row[key] for key in (
                "return_cny", "relative_to_spy_cny", "realized_usd", "unrealized_usd", "commission_usd",
                "margin_interest_usd", "borrow_usd", "leverage", "orders", "fills", "valuation_status",
            )} for row in report["accounts"][:24]
        ],
    }
    fallback = Review(
        summary=f"{summary['orders']} orders, {summary['fills']} fills across {summary['number_of_books']} paper books.",
        corrections=[], unresolved=["Prediction labels and causal attribution require independent evidence."],
    )
    local = "Review observed accounting counts. Offer hypotheses only, without assigning cause from single outcomes. " + json.dumps(summary, default=str)
    route = await router.run("private-review:" + close.isoformat(), "", local, fallback,
                             level="low", admitted=False, review=True)
    material = json.dumps(report, ensure_ascii=False, sort_keys=True, default=str)
    bundle = {
        "accounting": json.loads(material), "accounting_sha256": hashlib.sha256(material.encode()).hexdigest(),
        "interpretation": route.output.model_dump(mode="json"), "backend": route.backend, "inference": route.metadata(),
    }
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as file:
        temporary = Path(file.name)
        json.dump(bundle, file, ensure_ascii=False, default=str)
    try:
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
