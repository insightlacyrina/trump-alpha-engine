import asyncio
import json
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import httpx
import pytest

from ingestion.plugins.edgar import DJT_CIK, Edgar

USER_AGENT = "Example Research postmaster@example.org"
AS_OF = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
FILING = "0001849635-26-000012"
HOLDINGS = "0001849635-26-000013"
SKIPPED = "0001849635-26-000014"


def _submissions(rows, name="Example issuer", ticker="DJT"):
    columns = {
        "accessionNumber": [a for a, form, t in rows],
        "form": [form for a, form, t in rows],
        "acceptanceDateTime": [t.isoformat() for a, form, t in rows],
        "filingDate": [t.date().isoformat() for a, form, t in rows],
        "primaryDocument": ["test.htm"] * len(rows),
        "items": ["1.01"] * len(rows),
    }
    return {"name": name, "tickers": [ticker], "filings": {"recent": columns, "files": []}}


async def test_edgar_headers_forms_resume_and_shared_request_schedule():
    seen_requests = []
    opened = AS_OF - timedelta(minutes=20)

    def server(req):
        seen_requests.append((asyncio.get_running_loop().time(), req.url.host, req.url.path))
        assert req.headers["User-Agent"] == USER_AGENT
        assert req.headers["Accept-Encoding"] == "gzip, deflate"
        assert req.headers["Host"] == req.url.host
        if req.url.host == "data.sec.gov":
            if req.url.path.endswith(f"CIK{DJT_CIK}.json"):
                rows = [
                    (FILING, "8-K/A", opened),
                    (HOLDINGS, "SCHEDULE 13G/A", opened),
                    (SKIPPED, "10-Q", opened),
                ]
                return httpx.Response(200, json=_submissions(rows))
            assert req.url.path.endswith("CIK0000320193.json")
            return httpx.Response(200, json=_submissions([(FILING, "8-K/A", opened)], ticker="AAPL"))
        assert req.url.host == "www.sec.gov" and req.url.path.endswith("/test.htm")
        return httpx.Response(200, text="<main><p>Company announces a material agreement.</p></main>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        plugin = Edgar(client, USER_AGENT, ["CIK" + DJT_CIK, "320193"], clock=lambda: AS_OF)
        first = await plugin.fetch(None)
        second = await plugin.fetch(first.cursor)

    assert [e.id for e in first.events] == [f"sec:{FILING}", f"sec:{HOLDINGS}"]
    assert second.events == [] and second.cursor == first.cursor
    disclosure, owner = first.events
    assert disclosure.topic == "raw.sec" and disclosure.published_at == opened
    assert disclosure.metadata["monitored_ciks"] == ["0000320193", DJT_CIK]
    assert disclosure.metadata["tickers"] == ["AAPL", "DJT"]
    assert "Company announces a material agreement." in disclosure.text
    assert disclosure.metadata["form"] == "8-K/A" and disclosure.metadata["local_only"] is False
    assert owner.metadata["form"] == "13G/A" and owner.metadata["local_only"] is True
    assert sum(host == "www.sec.gov" for _, host, _ in seen_requests) == 2
    stamps = [stamp for stamp, _, _ in seen_requests]
    assert all(following - previous >= 0.115 for previous, following in pairwise(stamps))


async def test_sec_recent_attachment_not_found_is_retried_before_cursor_ack():
    wanted = True

    def server(req):
        if req.url.host == "data.sec.gov":
            return httpx.Response(200, json=_submissions([(FILING, "S-4", AS_OF - timedelta(seconds=30))]))
        return httpx.Response(404) if wanted else httpx.Response(200, text="Merger agreement registered.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        plugin = Edgar(client, USER_AGENT, [], clock=lambda: AS_OF)
        unavailable = await plugin.fetch(None)
        assert unavailable.events == []
        wanted = False
        available = await plugin.fetch(unavailable.cursor)
    assert available.events[0].text.endswith("Merger agreement registered.")


def test_sec_rejects_undeclared_bot_header():
    with pytest.raises(ValueError, match="organization name and a monitored email"):
        Edgar(None, "unknownbot/1.0", [])


async def test_edgar_resumes_from_archived_submissions_without_retrying_rate_limit():
    prior = AS_OF - timedelta(days=10)
    accepted = prior + timedelta(days=1)
    archive_filename = f"CIK{DJT_CIK}-submissions-001.json"
    calls = []

    def server(req):
        calls.append(req.url.path)
        if req.url.path.endswith(f"CIK{DJT_CIK}.json"):
            body = _submissions([])
            body["filings"]["files"] = [{"name": archive_filename, "filingTo": accepted.date().isoformat()}]
            return httpx.Response(200, json=body)
        if req.url.path.endswith(archive_filename):
            body = _submissions([(FILING, "4", accepted)])
            return httpx.Response(200, json=body["filings"]["recent"])
        return httpx.Response(429, headers={"Retry-After": "120"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        plugin = Edgar(client, USER_AGENT, [], clock=lambda: AS_OF)
        recovered = await plugin.fetch(json.dumps({"checked_at": prior.isoformat(), "seen": {}}))
        assert plugin._not_before - asyncio.get_running_loop().time() > 119

    assert len(calls) == 3 and calls[1].endswith(archive_filename)
    assert recovered.events[0].published_at == accepted
    assert recovered.events[0].metadata["archive_text_status"] == "http_429"
    assert recovered.events[0].metadata["local_only"] is True
