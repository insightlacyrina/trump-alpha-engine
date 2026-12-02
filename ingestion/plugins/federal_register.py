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
DOCUMENT_NUMBER = re.compile(r"(?<!\d)(?:\d{4}-\d{5}|[A-Z]\d+-\d+)(?!\d)")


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
        state = json.loads(cursor or "{}")
        if self.inspection:
            return await self._inspect(state, start, today)
        floor = recent_floor(self.lookback_days)
        rows = await self._published(min(start[0] or floor, floor), today)
        return await self._published_events(rows, state, start)

    async def _inspect(self, state: dict, start: tuple[str, set[str]], today: date) -> Batch:
        rows = await self._inspection_rows(state.get("checked_on"), today)
        tracked = state.get("versions", {})
        candidates: dict[str, tuple[datetime, str, dict]] = {}
        for row in rows:
            identifier = row.get("document_number")
            filed_at = row.get("filed_at")
            if not filed_at or not identifier or not row.get("title"):
                continue
            if str(row.get("type", "")).casefold() not in {"presidential document", "presdocu"}:
                continue
            updated = row.get("pdf_updated_at")
            value = max(iso_time(filed_at), iso_time(updated or filed_at)).astimezone(UTC)
            previous = candidates.get(identifier)
            if previous is None or previous[0] <= value:
                candidates[identifier] = (value, self._version(identifier, updated), row)
        events, elapsed = [], []
        for identifier, (value, version, row) in sorted(candidates.items(), key=lambda item: item[1][:2]):
            cursor_value = value.isoformat()
            prior = tracked.get(identifier)
            if prior and prior["seen"] >= cursor_value:
                continue
            baseline = not prior and "versions" not in state and (
                cursor_value < start[0] or (cursor_value == start[0] and version in start[1])
            )
            event_id = f"federal-register:{version}:public_inspection"
            if not baseline:
                text, url, _ = await self._full_text(row)
                events.append(self._event(row, event_id, text or "", url, prior and prior["event_id"],
                                          value if prior else None))
            elapsed.append((cursor_value, version))
            tracked[identifier] = {"event_id": event_id, "seen": cursor_value}
        return Batch(events, self._cursor(start, elapsed, tracked, checked_on=today.isoformat()))

    async def _published_events(self, rows: list[dict], state: dict, start: tuple[str, set[str]]) -> Batch:
        tracked = state.get("versions", {})
        candidates = {
            row["document_number"]: row for row in rows
            if row.get("document_number") and row.get("publication_date") and row.get("title")
        }
        events, elapsed = [], []
        for identifier, row in sorted(candidates.items(), key=lambda item: (item[1]["publication_date"], item[0])):
            prior = tracked.get(identifier)
            row_hash = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
            validators = prior if prior and row_hash == prior["row_hash"] else None
            text, url, headers = await self._full_text(row, validators)
            if text is None or (not text and prior and prior["full_text"]):
                continue
            body_hash = hashlib.sha256(" ".join(text.split()).encode()).hexdigest()
            fingerprint = hashlib.sha256(f"{row_hash}:{body_hash}".encode()).hexdigest()
            value = row["publication_date"]
            base_id = f"federal-register:{identifier}:published"
            if prior and prior["fingerprint"] == fingerprint:
                tracked[identifier] = {**prior, **headers}
                continue
            event_id = base_id
            if prior:
                revision_digest = hashlib.sha256((prior["event_id"] + ":" + fingerprint).encode()).hexdigest()
                event_id = f"{base_id}:{revision_digest[:20]}"
            baseline = not prior and "versions" not in state and (
                value < start[0] or (value == start[0] and identifier in start[1])
            )
            if not baseline:
                events.append(self._event(row, event_id, text, url, prior and prior["event_id"],
                                          datetime.now(UTC) if prior else None))
            elapsed.append((value, identifier))
            tracked[identifier] = {
                "event_id": event_id, "seen": value, "row_hash": row_hash, "fingerprint": fingerprint,
                "full_text": bool(text), **headers,
            }
        return Batch(events, self._cursor(start, elapsed, tracked))

    @staticmethod
    def _cursor(start, elapsed, tracked, **extra) -> str:
        current = json.loads(save_date_cursor(start, elapsed) or '{"date":"","ids":[]}')
        latest = sorted(tracked, key=lambda key: (tracked[key]["seen"], key), reverse=True)[:512]
        return json.dumps({**current, **extra, "versions": {key: tracked[key] for key in latest}})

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

    def _event(
        self, row: dict, event_id: str, text: str, text_url: str | None, revision_of: str | None,
        observed: datetime | None,
    ) -> RawEvent:
        identifier = row["document_number"]
        value = row["filed_at"] if self.inspection else row["publication_date"]
        stage = "public_inspection" if self.inspection else "published"
        pdf = official_url(row.get("pdf_url"))
        order_number = row.get("executive_order_number")
        timestamp = observed or (iso_time(value) if len(value) > 10 else eastern_date(value))
        precision = ("observed" if observed and not self.inspection else
                     "timestamp" if len(value) > 10 else "date")
        references = sorted(set(EO_REFERENCE.findall(text or "")) - {str(order_number)})
        correction_docs = DOCUMENT_NUMBER.findall(json.dumps(row.get("correction_of")))
        return RawEvent(
            id=event_id,
            source=self.name,
            topic="raw.policy",
            title=row["title"],
            url=official_url(row.get("html_url")) or pdf or f"https://www.federalregister.gov/d/{identifier}",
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
                "correction_document_keys": [f"federal-register:{number}" for number in sorted(set(correction_docs))],
                "revision_of": revision_of,
                "pdf_updated_at": row.get("pdf_updated_at"),
                "full_text_url": text_url,
                "has_full_text": bool(text),
                "pdf_url": pdf,
                "public_verified": True,
                "timestamp_precision": precision,
                "confirmation_required": self.inspection,
            },
        )

    async def _full_text(self, row: dict, previous: dict | None = None) -> tuple[str | None, str | None, dict]:
        for field in ("raw_text_url", "body_html_url", "full_text_xml_url"):
            url = official_url(row.get(field))
            if not url:
                continue
            with suppress(httpx.HTTPError, ElementTree.ParseError):
                conditional = {}
                if previous and url == previous.get("text_url"):
                    if previous.get("etag"):
                        conditional["If-None-Match"] = previous["etag"]
                    if previous.get("last_modified"):
                        conditional["If-Modified-Since"] = previous["last_modified"]
                response = await self.client.get(url, headers=conditional, follow_redirects=False)
                if response.status_code == 304 and conditional:
                    return None, url, {}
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
                    return text, url, {"text_url": url, "etag": response.headers.get("etag"),
                                       "last_modified": response.headers.get("last-modified")}
        return "", None, {}


def official_url(value: object) -> str | None:
    if isinstance(value, str):
        with suppress(ValueError):
            parts = urlsplit(value)
            if (parts.scheme == "https" and parts.hostname in OFFICIAL
                    and parts.username is None and parts.password is None and parts.port in {None, 443}):
                return value
    return None
