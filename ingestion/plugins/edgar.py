from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from common.models import RawEvent
from ingestion.service import Batch

from .support import EASTERN, eastern_date, iso_time, plain_html

API = "https://data.sec.gov/submissions"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"
DJT_CIK = "0001849635"
FORMS = {"8-K", "S-4", "4", "13D", "13G"}
OWNERSHIP_FORMS = {"4", "13D", "13G"}
ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")
OLD_INDEX = re.compile(r"CIK[0-9]{10}-submissions-[0-9]+\.json")
PATH_PART = re.compile(r"[A-Za-z0-9._-]+")
CONTACT = re.compile(r"\b[\w.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
MAX_DOCUMENT_BYTES = 5 * 1024**2
OVERLAP = timedelta(days=2)
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Filing:
    accession: str
    cik: str
    issuer: str
    tickers: tuple[str, ...]
    form: str
    reported_form: str
    accepted: datetime
    dated: bool
    filing_date: str
    primary: str
    items: str


def _filings(info: dict, columns: dict, cik: str, after: datetime) -> Iterator[Filing]:
    accessions = columns.get("accessionNumber", [])
    names = ("form", "acceptanceDateTime", "filingDate", "primaryDocument", "items")
    values = {name: columns.get(name, []) for name in names}
    issuer = str(info.get("name") or f"CIK {cik}")
    tickers = tuple(str(ticker) for ticker in (info.get("tickers") or []))
    for index, accession in enumerate(accessions):
        if not isinstance(accession, str) or not ACCESSION.fullmatch(accession):
            continue
        row = {name: str(col[index] or "") if index < len(col) else "" for name, col in values.items()}
        reported = row["form"].strip().upper()
        form = reported.removeprefix("SCHEDULE ").removeprefix("SC ")
        if form.removesuffix("/A") not in FORMS:
            continue
        try:
            has_time = "T" in row["acceptanceDateTime"]
            accepted = iso_time(row["acceptanceDateTime"]) if has_time else eastern_date(row["filingDate"])
        except ValueError:
            continue
        accepted = accepted.astimezone(UTC)
        if accepted >= after:
            yield Filing(
                accession,
                cik,
                issuer,
                tickers,
                form,
                reported,
                accepted,
                not has_time,
                row["filingDate"],
                row["primaryDocument"],
                row["items"],
            )


class Edgar:
    name = "sec-edgar"

    def __init__(
        self,
        client: httpx.AsyncClient,
        user_agent: str,
        ciks: Iterable[str],
        *,
        interval: float = 20,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        user_agent = user_agent.strip()
        if (
            not CONTACT.search(user_agent)
            or not CONTACT.sub("", user_agent).strip()
            or any(ord(char) < 32 or ord(char) > 126 for char in user_agent)
        ):
            raise ValueError("SEC_USER_AGENT requires an organization name and a monitored email address")
        normalized = [DJT_CIK]
        for value in ciks:
            value = str(value).strip().removeprefix("CIK")
            if not value.isascii() or not value.isdecimal() or not 1 <= len(value) <= 10 or not int(value):
                raise ValueError("SEC CIKs must be nonzero numbers with at most ten digits")
            normalized.append(value.zfill(10))
        self.client = client
        self.interval = interval
        self.clock = clock or (lambda: datetime.now(UTC))
        self.ciks = tuple(dict.fromkeys(normalized))
        self.headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
        self._start_lock = asyncio.Lock()
        self._next_start = 0.0
        self._not_before = 0.0

    async def _pace(self) -> None:
        # One schedule covers submissions and the archive hosts across every issuer.
        loop = asyncio.get_running_loop()
        async with self._start_lock:
            delay = max(self._next_start, self._not_before) - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next_start = loop.time() + 0.125

    def _respect_limit(self, response: httpx.Response) -> None:
        if response.status_code in {403, 429}:
            retry_after = response.headers.get("Retry-After", "")
            delay = 600 if response.status_code == 403 else 60
            if retry_after.isdecimal():
                delay = max(delay, int(retry_after))
            self._not_before = max(self._not_before, asyncio.get_running_loop().time() + delay)

    async def _json(self, url: str) -> dict:
        await self._pace()
        response = await self.client.get(
            url, headers={**self.headers, "Accept": "application/json"}, follow_redirects=False
        )
        self._respect_limit(response)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise TypeError("EDGAR returned an invalid submissions object")
        return result

    async def _primary_text(self, url: str) -> tuple[str, str]:
        if asyncio.get_running_loop().time() < self._not_before:
            return "", "sec_cooldown"
        await self._pace()
        async with self.client.stream("GET", url, headers=self.headers, follow_redirects=False) as response:
            self._respect_limit(response)
            if response.status_code in {403, 404, 410, 429}:
                return "", f"http_{response.status_code}"
            response.raise_for_status()
            body = bytearray()
            async for part in response.aiter_bytes():
                if len(body) + len(part) > MAX_DOCUMENT_BYTES:
                    return "", "too_large"
                body.extend(part)
            contents = body.decode(response.encoding or "utf-8", errors="replace")
        content = plain_html(contents) if contents.lstrip().startswith("<") else contents.strip()
        return content, "available" if content else "empty"

    async def _company(self, cik: str, floor: datetime) -> list[Filing]:
        try:
            info = await self._json(f"{API}/CIK{cik}.json")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            LOG.warning("SEC submissions unavailable for CIK %s", cik)
            return []
        filings = info.get("filings") or {}
        recent = filings.get("recent")
        if not isinstance(recent, dict):
            raise TypeError("EDGAR response omitted its current filing rows")
        results = list(_filings(info, recent, cik, floor))
        floor_date = floor.astimezone(EASTERN).date().isoformat()
        for archive in filings.get("files") or []:
            name = str(archive.get("name") or "")
            if (
                OLD_INDEX.fullmatch(name)
                and name.startswith(f"CIK{cik}")
                and str(archive.get("filingTo") or "") >= floor_date
            ):
                older = await self._json(f"{API}/{name}")
                results.extend(_filings(info, older, cik, floor))
        return results

    async def _event(self, filings: list[Filing], now: datetime) -> RawEvent | None:
        first = filings[0]
        tickers = sorted({ticker for filing in filings for ticker in filing.tickers})
        root = f"{ARCHIVES}/{int(first.cik)}/{first.accession.replace('-', '')}"
        index_url = f"{root}/{first.accession}-index.html"
        primary_parts = first.primary.split("/")
        has_primary = all(PATH_PART.fullmatch(part) and part not in {".", ".."} for part in primary_parts)
        primary_url = f"{root}/{first.primary}" if has_primary else index_url
        document, status = await self._primary_text(primary_url)
        if status == "http_404" and now - first.accepted < timedelta(minutes=5):
            return None  # The accepted index sometimes precedes its published primary attachment.
        issuer = first.issuer + (f" ({', '.join(tickers)})" if tickers else "")
        title = f"{issuer} · SEC {first.reported_form}"[:1500]
        header = f"{title}\nAccession {first.accession}. Filing date {first.filing_date}."
        if first.items:
            header += f" Items: {first.items}."
        return RawEvent(
            id=f"sec:{first.accession}",
            source=self.name,
            topic="raw.sec",
            title=title,
            text=f"{header}\n\n{document}" if document else header,
            url=index_url,
            published_at=first.accepted,
            received_at=now,
            metadata={
                "public_verified": True,
                "event_kind": "sec_filing",
                "form": first.form,
                "reported_form": first.reported_form,
                "filing_date": first.filing_date,
                "timestamp_precision": "date" if first.dated else "timestamp",
                "cik": first.cik,
                "monitored_ciks": sorted({filing.cik for filing in filings}),
                "tickers": tickers,
                "accession_number": first.accession,
                "items": first.items,
                "archive_text_status": status,
                "primary_document_url": primary_url,
                "local_only": first.form.removesuffix("/A") in OWNERSHIP_FORMS,
            },
        )

    async def fetch(self, cursor: str | None) -> Batch:
        now = self.clock().astimezone(UTC)
        state = json.loads(cursor) if cursor else {}
        previous_poll = iso_time(state["checked_at"]) if state else now
        floor = min(previous_poll, now) - OVERLAP
        seen = {key: iso_time(value) for key, value in state.get("seen", {}).items()}
        groups: dict[str, list[Filing]] = {}
        for cik in self.ciks:
            for row in await self._company(cik, floor):
                if row.accession not in seen:
                    groups.setdefault(row.accession, []).append(row)
        events = []
        for rows in sorted(groups.values(), key=lambda group: group[0].accepted):
            event = await self._event(rows, now)
            if event:
                events.append(event)
                seen[rows[0].accession] = rows[0].accepted
        checkpoint = {
            "checked_at": now.isoformat(),
            "seen": {
                accession: accepted.isoformat()
                for accession, accepted in seen.items()
                if accepted >= now - OVERLAP
            },
        }
        return Batch(events, json.dumps(checkpoint, sort_keys=True, separators=(",", ":")))
