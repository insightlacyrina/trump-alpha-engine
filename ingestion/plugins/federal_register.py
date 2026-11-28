from __future__ import annotations

import hashlib
import json
import re
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx

from common.models import RawEvent
from ingestion.service import Batch

from .support import (
    EASTERN,
    date_cursor,
    eastern_date,
    iso_time,
    plain_html,
    recent_floor,
    save_date_cursor,
)

API = "https://www.federalregister.gov/api/v1"
FIELDS = (
    "abstract",
    "body_html_url",
    "document_number",
    "executive_order_number",
    "full_text_xml_url",
    "html_url",
    "pdf_url",
    "publication_date",
    "signing_date",
    "title",
    "type",
    "raw_text_url",
    "executive_order_notes",
    "correction_of",
    "president",
    "subtype",
)
OFFICIAL = {
    "federalregister.gov",
    "www.federalregister.gov",
    "public-inspection.federalregister.gov",
    "www.govinfo.gov",
    "govinfo.gov",
}
CLAUSE_TAGS = {"HD", "P", "FP", "GPH", "ROW", "AUTH", "SECTNO", "FTNT"}
EO_REFERENCE = re.compile(r"\bExecutive\s+Order\s+(\d{5})\b", re.IGNORECASE)


class FederalRegister:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        inspection: bool = False,
        interval: float = 60,
        lookback_days: int = 5,
        president: str = "donald-trump",
    ):
        self.client = client
        self.inspection = inspection
        self.name = "federal_register_inspection" if inspection else "federal_register"
        self.interval = interval
        self.lookback_days = lookback_days
        self.president = president

    async def fetch(self, cursor: str | None) -> Batch:
        start = date_cursor(cursor)
        today = datetime.now(EASTERN).date()
        if self.inspection:
            last_poll = json.loads(cursor or "{}").get("checked_on")
            rows = await self._inspection_rows(last_poll, today)
        else:
            rows = await self._published(start[0] or recent_floor(self.lookback_days), today)
        candidates: dict[str, tuple[str, dict]] = {}
        for row in rows:
            identifier = row.get("document_number")
            filed_at = row.get("filed_at")
            value = filed_at if self.inspection else row.get("publication_date")
            if not value or not identifier or not row.get("title"):
                continue
            if self.inspection and str(row.get("type", "")).casefold() not in {
                "presidential document",
                "presdocu",
            }:
                continue
            updated = row.get("pdf_updated_at") if self.inspection else None
            version = self._version(identifier, updated)
            cursor_value = max(value, updated or value)
            if self.inspection:
                cursor_value = iso_time(cursor_value).astimezone(UTC).isoformat()
            if cursor_value > start[0] or (cursor_value == start[0] and version not in start[1]):
                candidates[version] = (cursor_value, row)
        ordered = sorted(candidates.items(), key=lambda pair: (pair[1][0], pair[0]))
        events = [await self._event(row, version) for version, (_, row) in ordered]
        result = save_date_cursor(start, [(value, version) for version, (value, _) in ordered])
        if self.inspection:
            state = json.loads(result) if result else {"date": "", "ids": []}
            result = json.dumps({**state, "checked_on": today.isoformat()})
        return Batch(events, result)

    @staticmethod
    def _version(identifier: str, updated: str | None) -> str:
        if updated:
            return f"{identifier}:{hashlib.sha256(updated.encode()).hexdigest()[:12]}"
        return identifier

    async def _inspection_rows(self, last_poll: str | None, today: date) -> list[dict]:
        response = await self.client.get(f"{API}/public-inspection-documents/current.json")
        response.raise_for_status()
        rows = response.json().get("results") or []
        if not last_poll:
            return rows
        day = date.fromisoformat(last_poll)
        while day < today:
            rows.extend(
                await self._paged(
                    "public-inspection-documents",
                    [
                        ("conditions[available_on]", day.isoformat()),
                        ("conditions[type][]", "PRESDOCU"),
                        ("per_page", "100"),
                    ],
                )
            )
            day += timedelta(days=1)
        return rows

    async def _published(self, start: str, today: date) -> list[dict]:
        params: list[tuple[str, str]] = [
            ("conditions[type][]", "PRESDOCU"),
            ("conditions[president]", self.president),
            ("conditions[presidential_document_type]", "executive_order"),
            ("conditions[publication_date][gte]", start),
            ("conditions[publication_date][lte]", today.isoformat()),
            ("order", "oldest"),
            ("per_page", "100"),
            *[("fields[]", field) for field in FIELDS],
        ]
        return await self._paged("documents", params)

    async def _paged(self, endpoint: str, params: list[tuple[str, str]]) -> list[dict]:
        rows: list[dict] = []
        page = 1
        while True:
            response = await self.client.get(f"{API}/{endpoint}.json", params=[*params, ("page", str(page))])
            response.raise_for_status()
            data = response.json()
            rows.extend(data.get("results") or [])
            if not data.get("next_page_url") and page >= int(data.get("total_pages") or 0):
                return rows
            page += 1

    async def _event(self, row: dict, version: str) -> RawEvent:
        identifier = row["document_number"]
        value = row["filed_at"] if self.inspection else row["publication_date"]
        stage = "public_inspection" if self.inspection else "published"
        text, text_url = await self._full_text(row)
        pdf = row.get("pdf_url")
        order_number = row.get("executive_order_number")
        timestamp: datetime = iso_time(value) if "T" in value or len(value) > 10 else eastern_date(value)
        references = sorted(set(EO_REFERENCE.findall(text or "")) - {str(order_number)})
        return RawEvent(
            id=f"federal-register:{version}:{stage}",
            source=self.name,
            topic="raw.policy",
            title=row["title"],
            url=row.get("html_url") or pdf or f"https://www.federalregister.gov/d/{identifier}",
            text=text or row.get("abstract") or "",
            published_at=timestamp,
            metadata={
                "document_key": f"federal-register:{identifier}",
                "document_stage": stage,
                "executive_order_number": order_number,
                "executive_order_references": references,
                "signing_date": row.get("signing_date"),
                "scheduled_publication_date": row.get("publication_date"),
                "presidential_subtype": row.get("subtype"),
                "correction_of": row.get("correction_of"),
                "pdf_updated_at": row.get("pdf_updated_at"),
                "full_text_url": text_url,
                "has_full_text": bool(text),
                "pdf_url": pdf,
                "public_verified": True,
                "timestamp_precision": "timestamp" if len(value) > 10 else "date",
            },
        )

    async def _full_text(self, row: dict) -> tuple[str, str | None]:
        for field in ("raw_text_url", "body_html_url", "full_text_xml_url"):
            url = row.get(field)
            if not url or urlsplit(url).hostname not in OFFICIAL:
                continue
            with suppress(httpx.HTTPError, ElementTree.ParseError):
                response = await self.client.get(url)
                response.raise_for_status()
                if field == "raw_text_url" and "html" not in response.headers.get("content-type", ""):
                    text = response.text.strip()
                elif field == "full_text_xml_url":
                    xml = ElementTree.fromstring(response.content)
                    text = "\n\n".join(
                        " ".join("".join(node.itertext()).split())
                        for node in xml.iter()
                        if node.tag.split("}")[-1] in CLAUSE_TAGS
                    ).strip()
                    if not text:
                        text = " ".join(" ".join(xml.itertext()).split())
                else:
                    text = plain_html(response.text)
                if text:
                    return text, str(response.url)
        return "", None
