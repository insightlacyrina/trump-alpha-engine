from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

import httpx

from portfolio.quotes import alpaca_headers
from portfolio.types import ACTIVE_STATUSES
from quant.calendar import EASTERN

URL = "https://data.alpaca.markets/v1/corporate-actions"


class CorporateActions:
    def __init__(self, client: httpx.AsyncClient, key: str, secret: str) -> None:
        self.client = client
        self.headers = alpaca_headers(key, secret)

    async def refresh(self, ledger, now: datetime) -> None:
        # Holdings sold after ex-date can still be entitled to a later cash payment.
        eligible = {}
        start = now - timedelta(days=120)
        for account in ledger.accounts():
            if account.kind in {"paper", "cash"}:
                continue
            symbols = {position.symbol for position in ledger.positions(account.account_id)}
            symbols.update(fill.symbol for fill in ledger.fills(account.account_id) if fill.at >= start)
            if symbols:
                eligible[account.account_id] = (account, symbols)
        batch = sorted({symbol for _, symbols in eligible.values() for symbol in symbols})
        if not batch:
            return
        today = now.astimezone(EASTERN).date()
        rows = []
        for start_at in range(0, len(batch), 40):
            data = await self.fetch(batch[start_at:start_at + 40], today)
            for name in ("forward_splits", "reverse_splits", "cash_dividends"):
                rows.extend((name, item) for item in data.get(name, []))
        rows.sort(key=lambda value: (value[1].get("ex_date") or "", value[0] == "cash_dividends"))
        for kind, row in rows:
            symbol = row["symbol"]
            for account, symbols in eligible.values():
                if symbol in symbols:
                    self.apply(ledger, account, kind, row, now)

    async def fetch(self, symbols: list[str], day: date) -> dict[str, list]:
        params = {"symbols": ",".join(symbols), "types": "forward_split,reverse_split,cash_dividend",
                  "start": (day - timedelta(days=120)).isoformat(), "end": day.isoformat(), "limit": "1000"}
        results: dict[str, list] = {}
        seen = set()
        while True:
            response = await self.client.get(URL, params=params, headers=self.headers, follow_redirects=False)
            response.raise_for_status()
            result = response.json(parse_float=Decimal)
            for kind, rows in result["corporate_actions"].items():
                results.setdefault(kind, []).extend(rows)
            token = result.get("next_page_token")
            if not token:
                return results
            if token in seen:
                raise ValueError("Corporate action pagination repeated")
            seen.add(token)
            params["page_token"] = token

    @staticmethod
    def apply(ledger, account, kind: str, row: dict, now: datetime) -> None:
        ex = datetime.combine(date.fromisoformat(row["ex_date"]), time.min, EASTERN)
        if not account.opened_at < ex <= now:
            return
        action_id = "alpaca:" + row["id"]
        symbol = row["symbol"]
        if kind == "cash_dividends":
            payable = row.get("payable_date")
            if account.kind == "synthetic_forward" or not payable or row.get("currency") not in {None, "", "USD"}:
                return
            paid = datetime.combine(date.fromisoformat(payable), time.min, EASTERN)
            if max(ex, paid) <= now:
                ledger.apply_dividend(account.account_id, action_id, symbol, Decimal(row["rate"]), now, ex_at=ex)
            return
        if any(order.symbol == symbol for order in ledger.orders(account.account_id, ACTIVE_STATUSES)):
            return
        ledger.apply_split(
            account.account_id, action_id, symbol, Decimal(row["new_rate"]) / Decimal(row["old_rate"]), ex,
            observed_at=now,
        )
