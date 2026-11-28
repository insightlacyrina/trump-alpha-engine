from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol, TypedDict

BAR_SIZE = timedelta(minutes=5)


class Bar(TypedDict):
    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


class MarketDataUnavailable(RuntimeError):
    pass


class MarketData(Protocol):
    async def bars(
        self,
        symbols: Sequence[str],
        start: datetime,
        end: datetime,
        *,
        extended: bool = False,
    ) -> Sequence[Bar]:
        """Return five-minute OHLCV bars using aware UTC bar-end timestamps."""
        ...


class YFinanceMarket:
    source_name = "Yahoo Finance 5m OHLCV via yfinance"
    intraday_retention = timedelta(days=59)

    def __init__(self, *, timeout: float = 10, retries: int = 1):
        self.timeout = timeout
        self.retries = retries
        self._lock = asyncio.Lock()

    async def bars(
        self,
        symbols: Sequence[str],
        start: datetime,
        end: datetime,
        *,
        extended: bool = False,
    ) -> list[Bar]:
        start = max(start, datetime.now(UTC) - self.intraday_retention)
        if start >= end or not symbols:
            return []
        async with self._lock:
            for attempt in range(self.retries + 1):
                try:
                    rows = await asyncio.to_thread(self._download, symbols, start, end, extended)
                    if rows or attempt == self.retries:
                        return rows
                except MarketDataUnavailable:
                    if attempt == self.retries:
                        raise
                await asyncio.sleep(2**attempt)
        return []

    def _download(self, symbols: Sequence[str], start: datetime, end: datetime, extended: bool) -> list[Bar]:
        import yfinance as yf

        # Yahoo's equity class-share notation uses '-' where many feeds use '.'.
        lookup = {symbol.replace(".", "-"): symbol for symbol in symbols}
        try:
            frame = yf.download(
                list(lookup),
                start=start - BAR_SIZE,
                end=end,
                interval="5m",
                group_by="ticker",
                auto_adjust=False,
                prepost=extended,
                ignore_tz=False,
                progress=False,
                threads=False,
                timeout=self.timeout,
                multi_level_index=True,
            )
        except Exception as exc:
            raise MarketDataUnavailable("Yahoo Finance download failed") from exc
        if frame is None or frame.empty:
            return []

        result: list[Bar] = []
        fields = ("Open", "High", "Low", "Close", "Volume")
        for vendor_symbol, symbol in lookup.items():
            if vendor_symbol not in frame.columns.get_level_values(0):
                continue
            for timestamp, opening, high, low, close, volume in frame[vendor_symbol][
                list(fields)
            ].itertuples():
                bar_end = timestamp.to_pydatetime().astimezone(UTC) + BAR_SIZE
                prices = (opening, high, low, close)
                if start <= bar_end <= end and all(math.isfinite(x) and x > 0 for x in prices):
                    result.append(
                        Bar(
                            symbol=symbol,
                            timestamp=bar_end,
                            open=float(opening),
                            high=float(high),
                            low=float(low),
                            close=float(close),
                            volume=float(volume) if math.isfinite(volume) and volume >= 0 else 0.0,
                        )
                    )
        return result
