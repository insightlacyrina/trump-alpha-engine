from __future__ import annotations

import asyncio
import calendar
import hashlib
import json
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx
from pydantic import ValidationError

from common.models import RawEvent
from ingestion.service import Batch

from .support import plain_html

BRIEFING_HOSTS = {"www.whitehouse.gov", "whitehouse.gov"}


def secure_host(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.username is None and parts.password is None
                and parts.port in {None, 443}):
            return parts.hostname
    except ValueError:
        return None
    return None


class RSSFeed:
    def __init__(self, client: httpx.AsyncClient, url: str, *, interval: float = 90,
                 trusted_hosts: set[str] | None = None) -> None:
        if urlsplit(url).scheme not in {"http", "https"} or not urlsplit(url).hostname:
            raise ValueError("RSS source requires an HTTP(S) URL")
        self.client = client
        self.url = url
        self.interval = interval
        self.name = "rss:" + hashlib.sha256(url.encode()).hexdigest()[:20]
        self.trusted_hosts = trusted_hosts or set()

    async def fetch(self, cursor: str | None) -> Batch:
        state = json.loads(cursor) if cursor else {}
        headers = {}
        if state.get("etag"):
            headers["If-None-Match"] = state["etag"]
        if state.get("last_modified"):
            headers["If-Modified-Since"] = state["last_modified"]
        reply = await self.client.get(self.url, headers=headers, follow_redirects=False)
        if reply.status_code == 304:
            return Batch([], cursor)
        reply.raise_for_status()
        if len(reply.content) > 5_000_000:
            raise ValueError("RSS feed exceeds its input size cap")
        parsed = await asyncio.to_thread(feedparser.parse, reply.content)
        if not parsed.entries and parsed.bozo:
            raise ValueError("Invalid RSS/Atom feed")
        events = []
        prior_ids = dict.fromkeys(state.get("seen", []))
        new_ids = []
        for entry in parsed.entries:
            link = entry.get("link")
            if not link or not entry.get("title"):
                continue
            url = urljoin(self.url, link)
            entry_id = str(entry.get("id") or url)
            identity = hashlib.sha256(f"{self.name}\0{entry_id}".encode()).hexdigest()
            new_ids.append(identity)
            if identity in prior_ids:
                continue
            event = self._event(entry, identity, url)
            if event is not None:
                events.append(event)
        return Batch(events, json.dumps({
            "etag": reply.headers.get("ETag"), "last_modified": reply.headers.get("Last-Modified"),
            "seen": list(dict.fromkeys([*new_ids, *prior_ids]))[:1024],
        }))

    def _event(self, entry, identity: str, url: str) -> RawEvent | None:
        title = plain_html(entry["title"])[:1500]
        content = "\n".join(x.get("value", "") for x in entry.get("content", [])) or entry.get("summary", "")
        stamp = entry.get("published_parsed") or entry.get("updated_parsed")
        published = datetime.fromtimestamp(calendar.timegm(stamp), UTC) if stamp else datetime.now(UTC)
        feed_host, article_host = secure_host(self.url), secure_host(url)
        metadata = {
            "public_verified": feed_host in self.trusted_hosts and article_host in self.trusted_hosts,
            "timestamp_precision": "timestamp" if stamp else "discovered",
        }
        priority = None
        for enclosure in entry.get("enclosures", []):
            mime = str(enclosure.get("type", ""))
            asset = urljoin(self.url, str(enclosure.get("href", "")))
            if (feed_host in BRIEFING_HOSTS and article_host in BRIEFING_HOSTS and mime.startswith(("audio/", "video/"))
                    and secure_host(asset) in self.trusted_hosts | BRIEFING_HOSTS):
                metadata.update(media_url=asset, media_mime=mime, official_briefing=True)
                if any(marker in title.casefold() for marker in ("briefing", "remarks", "speech", "address")):
                    priority = "P0"
                break
        try:
            return RawEvent(
                id=identity, source=self.name, topic="raw.media", title=title,
                text=plain_html(content)[:300_000], url=url, published_at=published,
                metadata=metadata, priority=priority,
            )
        except ValidationError:
            return None
