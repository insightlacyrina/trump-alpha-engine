from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx

from .quotes import TickerPattern, alpaca_headers

ASSETS = "https://paper-api.alpaca.markets/v2/assets"


@dataclass(frozen=True, slots=True)
class Asset:
    ticker: str
    tradable: bool
    marginable: bool
    shortable: bool
    easy_to_borrow: bool
    fractionable: bool
    asset_class: str
    exchange: str
    attributes: tuple[str, ...] = ()
    min_order_size: Decimal | None = None
    status: str = "active"
    observed_at: datetime | None = None
    borrow_status: str | None = None
    margin_requirement_long: Decimal | None = None
    margin_requirement_short: Decimal | None = None

    @property
    def tradeable(self) -> bool:
        return self.tradable


def _decimal(value) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and result > 0 else None


class AssetProvider:
    """Read instrument permissions from Alpaca's paper metadata endpoint."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        key: str,
        secret: str,
        *,
        ttl: timedelta = timedelta(minutes=10),
        clock: Callable[[], datetime] | None = None,
    ):
        self.client = client
        self._headers = alpaca_headers(key, secret)
        self.ttl = ttl
        self._clock = clock or (lambda: datetime.now(UTC))
        self._cache: dict[str, tuple[datetime, Asset | None]] = {}

    async def get(self, ticker: str) -> Asset | None:
        ticker = ticker.upper()
        if not TickerPattern.fullmatch(ticker):
            return None
        now = self._clock()
        cached = self._cache.get(ticker)
        if cached and timedelta(0) <= now - cached[0] <= self.ttl:
            return cached[1]
        try:
            response = await self.client.get(
                f"{ASSETS}/{ticker}", headers=self._headers, follow_redirects=False
            )
            if response.status_code == 404:
                self._cache[ticker] = (now, None)
                return None
            response.raise_for_status()
            row = response.json()
            if not isinstance(row, dict) or row.get("symbol") != ticker:
                return None
        except (httpx.HTTPError, ValueError):
            return None
        borrow = row.get("borrow_status")
        easy = borrow == "easy_to_borrow" if borrow is not None else row.get("easy_to_borrow") is True
        status = str(row.get("status") or "unknown")
        asset = Asset(
            ticker=ticker,
            tradable=status == "active" and row.get("tradable") is True,
            marginable=row.get("marginable") is True,
            shortable=row.get("shortable") is True,
            easy_to_borrow=easy,
            fractionable=row.get("fractionable") is True,
            asset_class=str(row.get("class") or ""),
            exchange=str(row.get("exchange") or ""),
            attributes=tuple(str(value) for value in row.get("attributes") or ()),
            min_order_size=_decimal(row.get("min_order_size")),
            status=status,
            observed_at=now,
            borrow_status=borrow,
            margin_requirement_long=_decimal(row.get("margin_requirement_long")),
            margin_requirement_short=_decimal(row.get("margin_requirement_short")),
        )
        self._cache[ticker] = (now, asset)
        return asset
