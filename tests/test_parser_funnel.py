from datetime import UTC, datetime, timedelta

import httpx
import pymupdf

from common.models import RawEvent
from funnel.service import Funnel
from parsers.service import Parser, disclosed_tickers

TIME = datetime(2025, 4, 4, 15, tzinfo=UTC)


def event(event_id: str, **updates) -> RawEvent:
    defaults = {
        "id": event_id, "source": "federal_register", "topic": "raw.policy",
        "title": "Executive Order on reciprocal tariffs", "url": "https://www.federalregister.gov/d/2025-06063",
        "text": "Section 1. The President hereby orders reciprocal tariffs on imports. Section 2. Exemptions apply.",
        "published_at": TIME, "metadata": {"document_key": "14257", "document_stage": "published",
                                           "public_verified": True},
    }
    return RawEvent(**{**defaults, **updates})


async def test_pdf_revision_and_authorized_attachment_hosts(tmp_path):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), "Section 1. A tariff shall take effect.")
        page.insert_text((72, 96), "Section 2. Existing exemptions are retained.")
        pdf_bytes = pdf.tobytes()

    def serve(request):
        assert request.url.host == "www.federalregister.gov"
        return httpx.Response(200, content=pdf_bytes)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        parser = Parser(tmp_path / "documents.sqlite3", client)
        first = await parser.parse(event("first", text="", metadata={
            "document_key": "14257", "pdf_url": "https://www.federalregister.gov/policy.pdf",
        }))
        assert first.metadata["pdf_parsed"] is True
        assert "Existing exemptions are retained" in first.text
        third = await parser.parse(event("third", text="Section 1. Tariff withdrawn.\nSection 2. Exemptions lapse.",
                                         published_at=TIME + timedelta(hours=2)))
        assert "-Section 1. A tariff shall take effect." in third.metadata["clause_diff"]
        assert "+Section 1. Tariff withdrawn." in third.metadata["clause_diff"]
        blocked = await parser.parse(event("untrusted", metadata={
            "pdf_url": "https://127.0.0.1/policy.pdf",
        }))
        assert blocked.metadata["pdf_parse_error"] == "ValueError"


async def test_funnel_dedup_is_replay_stable_and_accepts_binding_policy(tmp_path):
    funnel = Funnel(tmp_path / "funnel.sqlite3")
    first = await funnel.assess(event("first"))
    replay = await funnel.assess(event("first"))
    second = await funnel.assess(event("second"))
    assert first == replay and first.signal.priority == "P0"
    assert "tariffs" in first.signal.themes
    assert second.duplicate and second.reason == "exact_duplicate"
    missed = await funnel.assess(event("noise", url="https://example.org/news", topic="raw.media",
                                       title="Rain expected", text="A pleasant day", metadata={}))
    assert missed.signal is None and not missed.duplicate


def test_oge_extracts_only_explicit_symbols_in_transaction_text():
    rows = disclosed_tickers("John (ABC)\n| Share in Acme (ACME) | Purchase |\nTrading symbol: MSFT")
    assert [row["ticker"] for row in rows] == ["ACME", "MSFT"]


async def test_historical_indexing_skips_local_generation(tmp_path):
    class UnexpectedGeneration:
        async def complete(self, *_):
            raise AssertionError("Indexing historical material invoked generation")

    funnel = Funnel(tmp_path / "backfill.sqlite3", local=UnexpectedGeneration())
    disposition = await funnel.assess(event("backfill"), allow_local_reasoning=False)
    assert disposition.signal is not None
    assert disposition.signal.backend == "rules"
