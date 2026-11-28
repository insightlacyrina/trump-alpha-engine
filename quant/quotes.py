from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Protocol

import httpx

from .calendar import utc
from .market import MarketDataUnavailable

ALPACA_DATA = "https://data.alpaca.markets/v2/stocks/quotes"
QUOTE_MAX_AGE = timedelta(minutes=3)


class QuoteSource(Protocol):
    async def best_quotes(self, symbols: Sequence[str], as_of: datetime) -> dict[str, dict]: ...


class AlpacaIEXQuotes:
    """Public market BBO for the IEX venue through Alpaca's free market data API."""

    def __init__(self, client: httpx.AsyncClient, api_key: str, api_secret: str):
        self.client = client
        self._headers = {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret}
        self._request_lock = asyncio.Lock()
        self._next_request = 0.0

    async def _get(self, url: str, params: dict) -> dict:
        loop = asyncio.get_running_loop()
        async with self._request_lock:
            pause = self._next_request - loop.time()
            if pause > 0:
                await asyncio.sleep(pause)
            self._next_request = loop.time() + 0.35  # Below 200 requests per minute on this client.
        try:
            response = await self.client.get(
                url,
                headers=self._headers,
                params={**params, "feed": "iex"},
                timeout=5.0,
                follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict):
                raise TypeError("Unexpected response shape")
            return body
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            raise MarketDataUnavailable("Alpaca IEX quote request failed") from exc

    @staticmethod
    def _decode(row: dict, as_of: datetime) -> dict | None:
        try:
            timestamp = utc(row["t"])
            bid, ask = float(row["bp"]), float(row["ap"])
            bid_size, ask_size = int(row["bs"]), int(row["as"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if not (timestamp <= as_of and math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask):
            return None
        return {
            "bid": bid,
            "bid_size": bid_size,
            "ask": ask,
            "ask_size": ask_size,
            "timestamp": timestamp.isoformat(),
            "status": "stale" if as_of - timestamp > QUOTE_MAX_AGE else "available",
            "source": "Alpaca IEX venue BBO",
        }

    async def _preceding(self, symbol: str, as_of: datetime) -> dict | None:
        try:
            response = await self._get(
                ALPACA_DATA,
                {
                    "symbols": symbol,
                    "start": (as_of - QUOTE_MAX_AGE).isoformat(),
                    "end": as_of.isoformat(),
                    "sort": "desc",
                    "limit": 1,
                },
            )
        except MarketDataUnavailable:
            return None
        rows = (response.get("quotes") or {}).get(symbol, [])
        return self._decode(rows[0], as_of) if rows else None

    async def best_quotes(self, symbols: Sequence[str], as_of: datetime) -> dict[str, dict]:
        if not symbols:
            return {}
        response = await self._get(f"{ALPACA_DATA}/latest", {"symbols": ",".join(symbols)})
        quotes = response.get("quotes") or {}
        result = {}
        needs_prior = []
        for symbol in symbols:
            row = quotes.get(symbol)
            if row is None:
                continue
            try:
                timestamp = utc(row["t"])
            except (KeyError, TypeError, ValueError):
                continue
            if timestamp > as_of:
                needs_prior.append(symbol)
            elif (decoded := self._decode(row, as_of)) is not None:
                result[symbol] = decoded
        # A latest update may arrive between capturing the cutoff and reading the endpoint.
        if needs_prior:
            previous = await asyncio.gather(*(self._preceding(symbol, as_of) for symbol in needs_prior))
            result.update(
                (symbol, quote) for symbol, quote in zip(needs_prior, previous, strict=True) if quote
            )
        return result
