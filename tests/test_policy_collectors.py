from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from ingestion.plugins.federal_register import FederalRegister
from ingestion.plugins.oge import OFFICIAL_INDEX, OgeDisclosures
from ingestion.plugins.support import recent_floor
from ingestion.service import CursorStore, Ingestor


async def test_register_full_text_paging_and_timestamp_precision():
    document = {
        "document_number": "2025-06063",
        "title": "Regulating Imports With a Reciprocal Tariff",
        "publication_date": "2025-04-07",
        "signing_date": "2025-04-02",
        "executive_order_number": 14257,
        "raw_text_url": "https://www.federalregister.gov/documents/full_text/text/2025/04/07/2025-06063.txt",
        "html_url": "https://www.federalregister.gov/d/2025-06063",
        "pdf_url": "https://www.govinfo.gov/content/pkg/FR-2025-04-07/pdf/2025-06063.pdf",
    }
    fetched: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".txt"):
            assert request.url == document["raw_text_url"]
            return httpx.Response(
                200, text="Section 1. Reciprocating duties.\nThis modifies Executive Order 14195."
            )
        assert request.url.params["conditions[president]"] == "donald-trump"
        assert request.url.params["conditions[presidential_document_type]"] == "executive_order"
        page = int(request.url.params["page"])
        fetched.append(page)
        return httpx.Response(200, json={"results": [document] if page == 2 else [], "total_pages": 2})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        plugin = FederalRegister(client)
        batch = await plugin.fetch(json.dumps({"date": "2025-04-07", "ids": []}))
        assert len(batch.events) == 1
        event = batch.events[0]
        assert event.id == "federal-register:2025-06063:published"
        assert event.text.startswith("Section 1.")
        assert event.metadata["executive_order_references"] == ["14195"]
        assert event.metadata["has_full_text"]
        assert event.metadata["timestamp_precision"] == "date"
        assert event.published_at == datetime(2025, 4, 7, 4, tzinfo=UTC)
        assert fetched == [1, 2]
        assert not (await plugin.fetch(batch.cursor)).events


async def test_public_inspection_persists_cursor_and_emits_pdf_revisions():
    updated_at = "2025-04-04T08:45:07.000-04:00"

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/current.json")
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "document_number": "2025-06063",
                        "type": "Presidential Document",
                        "title": "Reciprocal Tariff",
                        "filed_at": "2025-04-04T08:45:00.000-04:00",
                        "publication_date": "2025-04-07",
                        "pdf_updated_at": updated_at,
                        "pdf_url": "https://public-inspection.federalregister.gov/2025-06063.pdf",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        plugin = FederalRegister(client, inspection=True)
        first = await plugin.fetch(None)
        assert len(first.events) == 1
        original = first.events[0]
        assert original.metadata["document_stage"] == "public_inspection"
        assert original.metadata["timestamp_precision"] == "timestamp"
        assert original.published_at == datetime(2025, 4, 4, 12, 45, tzinfo=UTC)
        assert not (await plugin.fetch(first.cursor)).events
        updated_at = "2025-04-04T10:30:07.000-04:00"
        changed = await plugin.fetch(first.cursor)
        revised = changed.events[0]
        assert revised.id != original.id
        assert revised.metadata["document_key"] == original.metadata["document_key"]


async def test_oge_scans_public_direct_pdfs_and_routes_only_to_graph():
    today = recent_floor(0)
    rows = [
        {
            "docDate": today,
            "title": '<a href="/201/Presiden.nsf/id/$FILE/report-278T.pdf">278-T</a>',
            "type": "Periodic Transaction Report",
            "name": "Donald J. Trump",
            "agency": "White House",
        },
        {
            "docDate": today,
            "title": '<a href="https://oge.box.com/shared/static/report.pdf">Annual 278e</a>',
            "type": "Annual Report",
            "name": "Donald J. Trump",
            "agency": "White House",
        },
        {
            "docDate": today,
            "title": '<a href="/201/Presiden.nsf/201+Request?OpenForm">278-T</a>',
            "type": "Periodic Transaction Report",
            "name": "Filer",
            "agency": "White House",
        },
        {"docDate": today, "title": '<a href="https://example.com/report.pdf">278e</a>', "type": "Annual"},
        {"docDate": today, "title": '<a href="/201/Presiden.nsf/id/$FILE/EA.pdf">Ethics Agreement</a>'},
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(OFFICIAL_INDEX)
        assert request.url.params["columns[0][data]"] == "docDate"
        assert request.url.params["order[0][dir]"] == "desc"
        return httpx.Response(200, json={"data": rows, "recordsFiltered": len(rows)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        plugin = OgeDisclosures(client)
        batch = await plugin.fetch(None)
        assert len(batch.events) == 2
        events = {item.metadata["form"]: item for item in batch.events}
        assert all(item.metadata["graph_only"] for item in events.values())
        assert events["278-T"].metadata["ptr_filing_deadline_days"] == 45
        assert events["278e"].metadata["ptr_filing_deadline_days"] is None
        assert events["278-T"].metadata["availability_after_receipt_days"] == 30
        assert not (await plugin.fetch(batch.cursor)).events


async def test_ingestor_keeps_cursor_until_publish_acknowledged(tmp_path):
    class Bus:
        count = 0

        async def publish(self, topic: str, key: str, payload: dict):
            assert topic == "raw.policy"
            assert key == payload["id"]
            self.count += 1
            if self.count == 1:
                raise RuntimeError("Disconnected")

    store = CursorStore(tmp_path / "cursors.sqlite3")
    ingestor = Ingestor(Bus(), store)
    response = {
        "data": [{"docDate": recent_floor(0), "title": "278e", "url": "https://www.oge.gov/report.pdf"}],
        "recordsFiltered": 1,
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response)),
    ) as client:
        plugin = OgeDisclosures(client)
        with pytest.raises(RuntimeError, match="Disconnected"):
            await ingestor.poll(plugin)
        assert store.get(plugin.name) is None
        assert await ingestor.poll(plugin) == 1
        assert store.get(plugin.name) is not None
        assert await ingestor.poll(plugin) == 0
