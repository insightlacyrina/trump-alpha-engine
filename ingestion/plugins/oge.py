from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from common.models import RawEvent
from ingestion.service import Batch

from .support import date_cursor, eastern_date, iso_time, recent_floor, save_date_cursor

OFFICIAL_INDEX = "https://extapps2.oge.gov/201/Presiden.nsf/API.xsp/v3/rest"
REPORT_HOSTS = {"oge.gov", "www.oge.gov", "www2.oge.gov", "extapps2.oge.gov", "oge.box.com"}
TABLE_COLUMNS = ("docDate", "title", "type", "name", "agency", "level")
TRANSACTION = re.compile(r"\b278[\s-]*t\b|periodic transaction report", re.IGNORECASE)
ANNUAL = re.compile(
    r"\b278e?\b|public financial disclosure report|annual financial disclosure", re.IGNORECASE
)


def _text(value: object) -> str:
    return BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True)


def _date(value: str) -> str:
    if "/" in value:
        return datetime.strptime(value, "%m/%d/%Y").date().isoformat()
    if len(value) > 10:
        # DataTables calls this Date Added and its ISO date is the official date of record.
        return iso_time(value).date().isoformat()
    return eastern_date(value).date().isoformat()


def _file_url(base: str, row: dict) -> str | None:
    title = BeautifulSoup(str(row.get("title") or ""), "html.parser")
    hrefs = [row.get("pdf_url"), row.get("pdfUrl"), row.get("url")]
    hrefs.extend(anchor["href"] for anchor in title.find_all("a", href=True))
    for href in hrefs:
        if not isinstance(href, str) or not href.strip():
            continue
        url = urljoin(base, href)
        parts = urlsplit(url)
        path = unquote(parts.path).casefold()
        if parts.scheme == "https" and parts.hostname in REPORT_HOSTS and path.endswith(".pdf"):
            return url
    return None


class OgeDisclosures:
    """Poll direct public PDF listings in the OGE disclosure index."""

    name = "oge_disclosures"

    def __init__(
        self,
        client: httpx.AsyncClient,
        url: str = OFFICIAL_INDEX,
        *,
        interval: float = 900,
        lookback_days: int = 30,
    ):
        self.client = client
        self.url = url
        self.interval = interval
        self.lookback_days = lookback_days

    async def fetch(self, cursor: str | None) -> Batch:
        start = date_cursor(cursor)
        floor = start[0] or recent_floor(self.lookback_days)
        requested_at = datetime.now(UTC)
        events: list[tuple[str, str, RawEvent]] = []
        page_size = 100
        offset = 0
        while True:
            params = {
                "draw": str(offset // page_size + 1),
                "start": str(offset),
                "length": str(page_size),
                "order[0][column]": "0",
                "order[0][dir]": "desc",
                "search[value]": "",
                "search[regex]": "false",
            }
            for index, column in enumerate(TABLE_COLUMNS):
                params.update(
                    {
                        f"columns[{index}][data]": column,
                        f"columns[{index}][name]": "",
                        f"columns[{index}][searchable]": "true",
                        f"columns[{index}][orderable]": "true",
                        f"columns[{index}][search][value]": "",
                        f"columns[{index}][search][regex]": "false",
                    }
                )
            response = await self.client.get(self.url, params=params)
            response.raise_for_status()
            data = response.json()
            rows = data["data"]
            if not isinstance(rows, list):
                raise TypeError("OGE index returned no row collection")
            page_dates = []
            for row in rows:
                if not row.get("docDate"):
                    continue
                day = _date(str(row["docDate"]))
                page_dates.append(day)
                if day < floor:
                    continue
                event = self._row(row, day, requested_at)
                if event and (day > start[0] or event.id not in start[1]):
                    events.append((day, event.id, event))
            offset += len(rows)
            if (
                not rows
                or offset >= int(data.get("recordsFiltered", offset))
                or (page_dates and max(page_dates) < floor)
            ):
                break
        events.sort(key=lambda item: item[:2])
        return Batch(
            [event for _, _, event in events], save_date_cursor(start, [(d, i) for d, i, _ in events])
        )

    def _row(self, row: dict, day: str, observed_at: datetime) -> RawEvent | None:
        title = _text(row.get("title"))
        category = _text(row.get("type"))
        label = f"{title} {category}"
        is_transaction = bool(TRANSACTION.search(label))
        if not is_transaction and not ANNUAL.search(label):
            return None
        url = _file_url(self.url, row)
        if not url:
            return None
        form = "278-T" if is_transaction else "278e"
        filer = _text(row.get("name"))
        agency = _text(row.get("agency"))
        identity = hashlib.sha256(url.encode()).hexdigest()
        return RawEvent(
            id=f"oge:{identity}",
            source=self.name,
            topic="raw.policy",
            url=url,
            title=title or f"{form} {filer}".strip(),
            text=f"{form} public disclosure. {filer}. {agency}.",
            published_at=eastern_date(day),
            received_at=observed_at,
            metadata={
                "document_key": f"oge:{identity}",
                "document_stage": "published",
                "form": form,
                "filer": filer,
                "agency": agency,
                "pdf_url": url,
                "index_url": self.url,
                "public_verified": True,
                "graph_only": True,
                "timestamp_precision": "date",
                "legal_lag_min": 30,
                "legal_lag_max": 45,
                "ptr_filing_deadline_days": 45 if is_transaction else None,
                "availability_after_receipt_days": 30,
                "filing_lag_applicability": "periodic transaction"
                if is_transaction
                else "release window only",
            },
        )
