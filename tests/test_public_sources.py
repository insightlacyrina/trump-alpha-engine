from datetime import UTC, datetime

import httpx

from ingestion.plugins.public_sources import (
    GDELT_DOC,
    TRUMP_TRUTH_RSS,
    TRUTH_ARCHIVE,
    WHITE_HOUSE_RSS,
    GdeltDiscovery,
    TrumpTruthRSS,
    TruthSocialArchive,
    WhiteHouseActions,
)


def feed(title, url, category):
    return f"""<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Policy</title><link>https://example.org</link>
      <item>
        <title>{title}</title><link>{url}</link><guid>event-1</guid>
        <category>{category}</category><pubDate>Fri, 27 Nov 2026 18:40:00 GMT</pubDate>
        <description>Additional duties shall apply from the effective date.</description>
      </item>
    </channel></rss>"""


async def test_public_feeds_preserve_provenance_and_conditional_cursor():
    calls = []

    def respond(request):
        calls.append(request)
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304)
        if str(request.url) == WHITE_HOUSE_RSS:
            body = feed(
                "Adjusting Imports",
                "https://www.whitehouse.gov/presidential-actions/2026/11/adjusting-imports/",
                "Executive Orders",
            )
        else:
            assert str(request.url) == TRUMP_TRUTH_RSS
            body = feed("Tariff post", "https://www.trumpstruth.org/statuses/43761", "News")
        return httpx.Response(200, headers={"ETag": '"v1"'}, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        primary = WhiteHouseActions(client)
        original = await primary.fetch(None)
        assert original.events[0].topic == "raw.policy"
        assert original.events[0].metadata["document_stage"] == "white_house_release"
        assert original.events[0].metadata["public_verified"]
        assert original.events[0].priority == "P0"
        assert not (await primary.fetch(original.cursor)).events
        assert calls[1].headers["If-None-Match"] == '"v1"'

        mirror = TrumpTruthRSS(client)
        copied = (await mirror.fetch(None)).events[0]
        assert copied.topic == "raw.social"
        assert copied.metadata["source_class"] == "mirror"
        assert copied.metadata["confirmation_required"]


async def test_github_archive_posts_are_historical_local_context_only():
    calls = []
    timestamp = "2025-10-26T14:00:00Z"

    def respond(request):
        calls.append(request)
        assert str(request.url) == TRUTH_ARCHIVE
        if request.headers.get("If-None-Match"):
            return httpx.Response(304)
        return httpx.Response(
            200,
            headers={"ETag": "archive"},
            json=[
                {
                    "id": "114132050804394743",
                    "created_at": timestamp,
                    "content": "<p>Tariff news.</p>",
                    "url": "https://truthsocial.com/@realDonaldTrump/114132050804394743",
                },
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        plugin = TruthSocialArchive(client)
        batch = await plugin.fetch(None)
        assert batch.events[0].text == "Tariff news."
        assert batch.events[0].metadata["historical_only"]
        assert batch.events[0].metadata["local_only"]
        assert not (await plugin.fetch(batch.cursor)).events
        assert len(calls) == 2


async def test_gdelt_is_discovery_only_and_deduplicates_poll_overlap():
    stamp = datetime(2026, 11, 27, 18, 45, tzinfo=UTC)
    article = {
        "url": "https://example.org/news/1",
        "title": "Tariff announcement reported",
        "seendate": "20261127T183500Z",
        "domain": "example.org",
    }

    def respond(request):
        assert str(request.url).split("?")[0] == GDELT_DOC
        assert request.url.params["mode"] == "ArtList"
        return httpx.Response(200, json={"articles": [article, article]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        plugin = GdeltDiscovery(client, clock=lambda: stamp)
        batch = await plugin.fetch(None)
        assert len(batch.events) == 1
        event = batch.events[0]
        assert event.metadata["timestamp_precision"] == "discovered"
        assert event.metadata["first_seen_at"] == "2026-11-27T18:35:00+00:00"
        assert not event.metadata["public_verified"]
        assert event.metadata["local_only"]
        assert not (await plugin.fetch(batch.cursor)).events
