from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from common.models import RawEvent
from ingestion.service import Batch

from .rss import BRIEFING_HOSTS, RSSFeed
from .support import iso_time, plain_html

WHITE_HOUSE_RSS = "https://www.whitehouse.gov/presidential-actions/feed/"
TRUMP_TRUTH_RSS = "https://www.trumpstruth.org/feed"
TRUTH_ARCHIVE = (
    "https://raw.githubusercontent.com/stiles/trump-truth-social-archive/main/data/truth_archive.json"
)
GDELT_DOC = "https://api.gdeltproject.org/api/v2/doc/doc"
GDELT_QUERY = '("Donald Trump" OR "White House") (tariff OR sanctions OR "executive order" OR trade)'
TRUTH_MIRROR_HOSTS = {"trumpstruth.org", "www.trumpstruth.org"}
TRUTH_NETWORK_HOSTS = {"truthsocial.com", "www.truthsocial.com"}
WHITE_HOUSE_ACTION = re.compile(r"^/presidential-actions/\d{4}/\d{2}/[^/]+/?$")
TRUTH_POST = re.compile(r"^/@realdonaldtrump/(?:posts/)?(\d{10,25})/?$", re.IGNORECASE)
TRUTH_MIRROR_POST = re.compile(r"^/(?:statuses|posts|status)/(\d{1,25})/?$", re.IGNORECASE)


class WhiteHouseActions(RSSFeed):
    def __init__(self, client: httpx.AsyncClient, *, interval: float = 90):
        super().__init__(client, WHITE_HOUSE_RSS, interval=interval, trusted_hosts=BRIEFING_HOSTS)
        self.name = "white_house_actions"

    def _event(self, entry, identity: str, url: str) -> RawEvent | None:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.hostname not in BRIEFING_HOSTS
            or not WHITE_HOUSE_ACTION.fullmatch(parts.path)
        ):
            return None
        event = super()._event(entry, identity, url)
        if event is None:
            return None
        types = [str(tag.get("term") or "").strip() for tag in entry.get("tags", [])]
        is_order = any(item.casefold() in {"executive orders", "executive order"} for item in types)
        return event.model_copy(
            update={
                "topic": "raw.policy",
                "priority": "P0" if is_order else event.priority,
                "metadata": {
                    **event.metadata,
                    "source_class": "official_presidential_action",
                    "document_stage": "white_house_release",
                    "action_types": types,
                    "action_feed": WHITE_HOUSE_RSS,
                },
            }
        )


class TrumpTruthRSS(RSSFeed):
    """The publisher's documented RSS endpoint for its independent Truth Social mirror."""

    def __init__(self, client: httpx.AsyncClient, *, interval: float = 90):
        super().__init__(
            client, TRUMP_TRUTH_RSS, interval=interval, trusted_hosts=TRUTH_MIRROR_HOSTS | TRUTH_NETWORK_HOSTS
        )
        self.name = "trumpstruth_rss"

    def _event(self, entry, identity: str, url: str) -> RawEvent | None:
        parts = urlsplit(url)
        if parts.scheme != "https":
            return None
        if parts.hostname in TRUTH_MIRROR_HOSTS:
            match = TRUTH_MIRROR_POST.fullmatch(parts.path)
        elif parts.hostname in TRUTH_NETWORK_HOSTS:
            match = TRUTH_POST.fullmatch(parts.path)
        else:
            return None
        if match is None:
            return None
        event = super()._event(entry, identity, url)
        if event is None:
            return None
        return event.model_copy(
            update={
                "topic": "raw.social",
                "metadata": {
                    **event.metadata,
                    "source_class": "mirror",
                    "confirmation_required": True,
                    "mirror_feed": TRUMP_TRUTH_RSS,
                    "mirror_post_id": match.group(1),
                },
            }
        )


def _conditional(state: dict) -> dict[str, str]:
    return {
        header: state[key]
        for header, key in (("If-None-Match", "etag"), ("If-Modified-Since", "last_modified"))
        if state.get(key)
    }


def _validators(response: httpx.Response) -> dict:
    return {"etag": response.headers.get("ETag"), "last_modified": response.headers.get("Last-Modified")}


class TruthSocialArchive:
    """Bootstrap historical context from the discontinued stiles GitHub mirror."""

    name = "truth_social_github_archive"

    def __init__(self, client: httpx.AsyncClient, *, interval: float = 86400, limit: int = 1000):
        if limit < 0:
            raise ValueError("Archive limit must be zero for all posts or a positive count")
        self.client = client
        self.interval = interval
        self.limit = limit

    async def fetch(self, cursor: str | None) -> Batch:
        state = json.loads(cursor or "{}")
        async with self.client.stream(
            "GET", TRUTH_ARCHIVE, headers=_conditional(state), follow_redirects=False
        ) as response:
            if response.status_code == 304:
                return Batch([], cursor)
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 32_000_000:
                    raise ValueError("Truth Social archive exceeds 32 MB")
                body.extend(chunk)
            validators = _validators(response)
        if state.get("sha256") == (digest := hashlib.sha256(body).hexdigest()):
            return Batch([], json.dumps({**state, **validators}))
        events = await asyncio.to_thread(self._events, body, state.get("through", ""))
        through = events[-1].published_at.isoformat() if events else state.get("through", "")
        return Batch(events, json.dumps({**validators, "through": through, "sha256": digest}))

    def _events(self, body: bytearray, through: str) -> list[RawEvent]:
        rows = json.loads(body)
        if not isinstance(rows, list):
            raise TypeError("Truth Social archive must be a JSON array")
        candidates = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("created_at") or not str(row.get("id", "")).isdigit():
                continue
            url = str(row.get("url") or "")
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or parsed.hostname not in TRUTH_NETWORK_HOSTS
                or not TRUTH_POST.fullmatch(parsed.path)
            ):
                continue
            try:
                published = iso_time(row["created_at"]).astimezone(UTC)
            except (ValueError, TypeError, OverflowError):
                continue
            if published.isoformat() > through:
                candidates.append((published, str(row["id"]), url, str(row.get("content") or "")))
        candidates.sort(key=lambda candidate: candidate[:2])
        if self.limit:
            candidates = candidates[-self.limit :]
        events = []
        for published, identifier, url, content in candidates:
            text = plain_html(content)[:100_000]
            events.append(
                RawEvent(
                    id=f"truth-github:{identifier}",
                    source=self.name,
                    topic="raw.social",
                    title=text.splitlines()[0][:280] if text else "Archived Truth Social post",
                    text=text,
                    url=url,
                    published_at=published,
                    metadata={
                        "source_class": "historical_archive",
                        "archive_url": TRUTH_ARCHIVE,
                        "local_only": True,
                        "historical_only": True,
                        "public_verified": False,
                        "timestamp_precision": "timestamp",
                    },
                )
            )
        return events


class GdeltDiscovery:
    def __init__(
        self,
        client: httpx.AsyncClient,
        query: str = GDELT_QUERY,
        *,
        interval: float = 300,
        clock: Callable[[], datetime] | None = None,
    ):
        if not query.strip() or not 60 <= interval:
            raise ValueError("GDELT discovery needs a query and at least 60 seconds between polls")
        self.client = client
        self.query = query
        self.interval = interval
        self._clock = clock or (lambda: datetime.now(UTC))
        self.name = "gdelt:" + hashlib.sha256(query.encode()).hexdigest()[:12]

    async def fetch(self, cursor: str | None) -> Batch:
        state = json.loads(cursor or "{}")
        request = {
            "query": self.query,
            "mode": "ArtList",
            "format": "json",
            "sort": "DateDesc",
            "timespan": "1h",
            "maxrecords": 100,
        }
        response = await self.client.get(
            GDELT_DOC, params=request, headers=_conditional(state), follow_redirects=False
        )
        if response.status_code == 304:
            return Batch([], cursor)
        response.raise_for_status()
        if len(response.content) > 2_000_000:
            raise ValueError("GDELT discovery exceeds 2 MB")
        data = response.json()
        rows = data.get("articles", []) if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise TypeError("GDELT DOC response must contain an article list")
        prior = dict.fromkeys(state.get("seen", []))
        new = {}
        records = []
        now = self._clock()
        for row in rows:
            if not isinstance(row, dict):
                continue
            event = self._event(row, now)
            if event is None or event.id in new:
                continue
            new[event.id] = None
            if event.id not in prior:
                records.append(event)
        records.sort(key=lambda event: (event.published_at, event.id))
        seen = list(new | prior)[:1024]
        return Batch(records, json.dumps({**_validators(response), "seen": seen}))

    def _event(self, row: dict, now: datetime) -> RawEvent | None:
        title = plain_html(str(row.get("title") or ""))[:1500]
        url = str(row.get("url") or "")
        parts = urlsplit(url)
        if not title or parts.scheme not in {"http", "https"} or not parts.hostname:
            return None
        try:
            seen = datetime.strptime(str(row.get("seendate")), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        except ValueError:
            return None
        if seen > now:
            return None
        identity = "gdelt:" + hashlib.sha256(url.encode()).hexdigest()
        try:
            return RawEvent(
                id=identity,
                source=self.name,
                topic="raw.media",
                title=title,
                text="",
                url=url,
                published_at=seen,
                received_at=now,
                metadata={
                    "source_class": "discovery",
                    "first_seen_at": seen.isoformat(),
                    "source_index": GDELT_DOC,
                    "outlet": str(row.get("domain") or parts.hostname),
                    "timestamp_precision": "discovered",
                    "public_verified": False,
                    "confirmation_required": True,
                    "local_only": True,
                },
            )
        except ValidationError:
            return None
