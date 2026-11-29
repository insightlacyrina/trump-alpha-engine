from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx

LOG = logging.getLogger(__name__)
FRANKFURT = ZoneInfo("Europe/Berlin")
ECB_REFERENCE = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"


@dataclass(frozen=True, slots=True)
class FXRate:
    timestamp: datetime
    rate: Decimal
    source_url: str
    source: str
    observed_date: date
    fetched_at: datetime
    precision: str = "date"
    base: str = "USD"
    quote: str = "CNY"


class FXProvider:
    """Cache the ECB daily CNY/USD cross rate for display and valuation."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        cache_for: timedelta = timedelta(minutes=30),
        max_age: timedelta = timedelta(days=5),
        clock: Callable[[], datetime] | None = None,
    ):
        self.client = client
        self.cache_for = cache_for
        self.max_age = max_age
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = asyncio.Lock()
        self._rate: FXRate | None = None
        self._checked_at: datetime | None = None
        self._etag: str | None = None
        self._modified: str | None = None
        self._failure: str | None = None

    @property
    def last_error(self) -> str | None:
        return self._failure

    async def get(self, now: datetime | None = None) -> FXRate | None:
        now = now or self._clock()
        async with self._lock:
            cache_for = min(self.cache_for, timedelta(minutes=1)) if self._failure else self.cache_for
            elapsed = now - self._checked_at if self._checked_at else None
            if elapsed is None or elapsed < timedelta(0) or elapsed >= cache_for:
                await self._refresh(now)
            observed = now.astimezone(FRANKFURT).date()
            if self._rate and 0 <= (observed - self._rate.observed_date).days <= self.max_age.days:
                return self._rate
            return None

    async def _refresh(self, now: datetime) -> None:
        headers = {"Accept": "application/xml"}
        if self._etag:
            headers["If-None-Match"] = self._etag
        if self._modified:
            headers["If-Modified-Since"] = self._modified
        try:
            response = await self.client.get(ECB_REFERENCE, headers=headers, follow_redirects=False)
            if response.status_code != 304:
                response.raise_for_status()
                rate = _parse(response.content, now)
                if rate.observed_date > now.astimezone(FRANKFURT).date():
                    raise ValueError("ECB delivered a future reference observation")
                self._rate = rate
                self._etag = response.headers.get("ETag")
                self._modified = response.headers.get("Last-Modified")
            self._failure = None
        except (httpx.HTTPError, ElementTree.ParseError, ValueError, InvalidOperation) as error:
            self._failure = type(error).__name__
            LOG.warning("ECB forex reference refresh failed (%s)", self._failure)
        self._checked_at = now


def _parse(body: bytes, now: datetime) -> FXRate:
    root = ElementTree.fromstring(body)
    observed = next((item for item in root.iter() if item.get("time")), None)
    if observed is None:
        raise ValueError("Missing ECB observation date")
    day = date.fromisoformat(observed.attrib["time"])
    currencies = {
        entry.get("currency"): Decimal(entry.attrib["rate"])
        for entry in observed
        if entry.get("currency") in {"USD", "CNY"} and "rate" in entry.attrib
    }
    dollar, yuan = currencies.get("USD"), currencies.get("CNY")
    if not dollar or not yuan or not all(rate.is_finite() and rate > 0 for rate in (dollar, yuan)):
        raise ValueError("Missing or invalid EUR reference observations")
    with localcontext() as context:
        context.prec = 34
        cross = yuan / dollar
    return FXRate(
        timestamp=datetime.combine(day, time.min, FRANKFURT),
        rate=cross,
        source_url=ECB_REFERENCE,
        source="European Central Bank daily EUR cross",
        observed_date=day,
        fetched_at=now,
    )
