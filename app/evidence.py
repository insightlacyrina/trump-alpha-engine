from __future__ import annotations

import logging
import re
from datetime import datetime
from urllib.parse import urlsplit

import httpx

from common.models import RawEvent
from llm_router.context import OFFICIAL_HOSTS, clean_text, public_url

LOGGER = logging.getLogger(__name__)
FEDERAL_SEARCH = "https://www.federalregister.gov/api/v1/documents.json"


async def find_evidence(
    event: RawEvent, client: httpx.AsyncClient, prior: list[dict], as_of: datetime, *, use_network: bool = True,
) -> list[dict]:
    sources: list[dict] = []
    if event.metadata.get("public_verified") is True and urlsplit(event.url).hostname in OFFICIAL_HOSTS:
        sources.append({"title": event.title, "url": public_url(event.url), "text": event.text})
    for row in prior:
        url = str(row.get("url") or row.get("source_url") or "")
        if row.get("public_verified") is True and urlsplit(url).hostname in OFFICIAL_HOSTS:
            sources.append({"title": str(row.get("title", "")), "url": public_url(url),
                            "text": str(row.get("text") or row.get("summary") or "")})
    if use_network and len(sources) < 4:
        words = re.findall(r"[A-Za-z0-9-]{3,}", clean_text(event.title))
        if words:
            params = [
                ("conditions[term]", " ".join(words[:16])), ("per_page", "4"),
                ("conditions[publication_date][lte]", as_of.date().isoformat()),
                ("fields[]", "title"), ("fields[]", "abstract"), ("fields[]", "html_url"),
            ]
            try:
                reply = await client.get(FEDERAL_SEARCH, params=params, timeout=8)
                reply.raise_for_status()
                for row in reply.json().get("results", []):
                    url = str(row.get("html_url") or "")
                    if row.get("title") and urlsplit(url).hostname in OFFICIAL_HOSTS:
                        sources.append({"title": row["title"], "url": public_url(url),
                                        "text": str(row.get("abstract") or "")})
            except (httpx.HTTPError, ValueError) as exc:
                LOGGER.info("Federal Register verification search unavailable (%s)", type(exc).__name__)
    return list({item["url"]: item for item in sources}.values())[:4]
