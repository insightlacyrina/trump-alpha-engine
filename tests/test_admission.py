from datetime import UTC, datetime, timedelta

from app.state import State
from common.models import RawEvent
from llm_router.context import cloud_public, strategy_prompts

NOW = datetime(2026, 4, 1, 18, tzinfo=UTC)


def event(index, **changes):
    fields = {
        "id": str(index), "source": "federal_register", "topic": "raw.policy", "title": f"Order {index}",
        "text": "A new tariff measure", "url": f"https://www.federalregister.gov/d/2026-{index}",
        "published_at": NOW, "metadata": {"public_verified": True},
    }
    return RawEvent(**{**fields, **changes})


def test_admission_preserves_hard_ratio_and_ranks_research_value(tmp_path):
    state = State(tmp_path / "workflow.sqlite3")
    try:
        for index in range(40):
            value = event(index)
            state.accept(value, NOW)
            if index < 6:
                data = {"priority": "P0" if index % 2 == 0 else "P1", "score": 5 - index,
                        "inference_value": {"value_of_information": index / 5}}
                state.screen(value, data, NOW, 1, eligible=index != 4)
            else:
                state.finish(value.id, NOW, {}, countable=True)
        state.admit(NOW + timedelta(seconds=2), 5)
        rows = state.pending("analysis", NOW + timedelta(seconds=2))
        assert [row["id"] for row in rows if row["admitted"]] == ["3", "5"]
        assert state.claim_cloud_attempt("0")
        assert not state.claim_cloud_attempt("0")
    finally:
        state.close()


def test_private_fields_and_ownership_filings_stay_out_of_cloud():
    source = event(1)
    assert cloud_public(source, set())
    assert not cloud_public(event(2, topic="raw.sec", url="https://www.sec.gov/document",
                                  metadata={"public_verified": True, "form": "4/A"}), set())
    assert not cloud_public(event(3, metadata={"public_verified": True, "local_only": True}), set())
    assert not cloud_public(event(4, metadata={"public_verified": True, "graph_only": True}), set())

    source = event(
        5, url="https://www.federalregister.gov/d/2026-05?secret_parameter=yes",
        text="Public tariff evidence.\nMy account balance is PRIVATEAMOUNT.",
        metadata={"public_verified": True, "account": "PRIVATEMETADATA", "clause_diff": "public diff"},
    )
    prompt, local, _ = strategy_prompts(source, NOW, [], [], [], {})
    for packed in (prompt, local):
        assert "private" not in packed.lower()
        assert "secret_parameter" not in packed
        assert "public diff" in packed
