from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

from storage.graph import PolicyGraph
from storage.market import MarketStore
from storage.vector import VectorHistory

EVENT_AT = datetime(2025, 4, 2, 20, 30, tzinfo=UTC)
LATER = EVENT_AT + timedelta(days=1)


def test_policy_graph_is_persistent_with_two_hop_exposures_and_delayed_disclosures(tmp_path):
    path = tmp_path / "policy.kuzu"
    graph = PolicyGraph(path)
    themes = graph.themes_for("Reciprocal tariffs and prescription drug pricing")
    assert themes == ["tariffs", "drug_pricing"]
    exposures = graph.two_hop(themes)
    assert {row["target_type"] for row in exposures} == {"TariffCode", "Regulator", "Region"}
    assert {row["ticker"] for row in exposures} >= {"NUE", "SLX", "PFE"}
    assert all(row["revenue_pct"] is None for row in exposures)

    graph.record_oge(
        "oge-1",
        "https://www.oge.gov/disclosure",
        EVENT_AT,
        "# Delayed example",
        holdings=[{"ticker": "SLX", "description": "Reported holding"}],
    )
    graph.close()

    reopened = PolicyGraph(path)
    try:
        assert reopened.two_hop(themes) == exposures
        assert reopened.query(
            """
            MATCH (d:Disclosure)-[:REPORTS]->(fund:ETF)
            RETURN d.id AS id, fund.id AS ticker, d.legal_lag_min AS lo, d.legal_lag_max AS hi
            """
        ) == [{"id": "oge-1", "ticker": "SLX", "lo": 30, "hi": 45}]
    finally:
        reopened.close()


def test_hybrid_retrieval_filters_future_and_self_from_disk_across_threads(tmp_path):
    path = tmp_path / "history"
    history = VectorHistory(path, dimensions=2)
    history.upsert(
        "past",
        "reciprocal steel tariffs",
        [0, 1],
        {"published_at": EVENT_AT, "public_verified": True},
    )
    history.upsert("other", "federal education grants", [1, 0], {"occurred_at": EVENT_AT})
    history.upsert("current", "steel tariffs", [1, 0], {"occurred_at": LATER - timedelta(seconds=1)})
    history.upsert("future", "reciprocal steel tariffs", [1, 0], {"published_at": LATER})
    history.close()

    reopened = VectorHistory(path, dimensions=2)
    try:
        with ThreadPoolExecutor(2) as executor:
            result = executor.submit(
                reopened.search,
                "steel tariffs",
                [1, 0],
                as_of=LATER,
                exclude_event_id="current",
            ).result()
            executor.submit(
                reopened.upsert,
                "later",
                "unrelated event",
                [1, 0],
                {"published_at": LATER},
            ).result()
        assert {entry["event_id"] for entry in result} == {"past", "other"}
        assert all(entry["score"] > 0 for entry in result)
        # Lexical evidence overcomes a worse dense match.
        assert result[0]["event_id"] == "past"
        assert (
            next(entry for entry in result if entry["event_id"] == "past")["text"]
            == "reciprocal steel tariffs"
        )
        public = reopened.search("steel tariffs", [1, 0], as_of=LATER, public_only=True)
        assert [entry["event_id"] for entry in public] == ["past"]
    finally:
        reopened.close()


def test_market_uses_quote_availability_and_each_car_horizon_after_reopen(tmp_path):
    path = tmp_path / "market.duckdb"
    store = MarketStore(path)
    hour_later = EVENT_AT + timedelta(hours=1)
    store.write_quotes(
        [
            {"symbol": "NUE", "timestamp": EVENT_AT, "close": 100, "available_at": EVENT_AT},
            {"symbol": "NUE", "timestamp": EVENT_AT, "close": 105, "available_at": hour_later},
        ]
    )
    store.write_event_study(
        "event-1",
        "NUE",
        car_1h=0.025,
        benchmark="SPY",
        tags=["tariffs"],
        occurred_at=EVENT_AT,
        available_1h=hour_later,
    )
    store.write_event_study(
        "event-1",
        "NUE",
        car_1h=0.9,
        car_1d=-0.03,
        occurred_at=EVENT_AT,
        available_1h=LATER,
        available_1d=LATER,
    )
    store.write_iv("NUE", EVENT_AT, "2025-04-17", 0.42, "fixture")
    store.close()

    reopened = MarketStore(path)
    try:
        assert reopened.latest_quotes(["NUE"], as_of=EVENT_AT)[0]["close"] == 100
        assert reopened.latest_quotes(["NUE"], as_of=hour_later)[0]["close"] == 105
        assert reopened.event_studies(["event-1"], as_of=EVENT_AT) == []
        row = reopened.historical_car("NUE", ["tariffs"], as_of=hour_later)[0]
        assert row["car_1h"] == 0.025
        assert row["available_1h"] == hour_later
        assert row["car_1d"] is None
        assert row["available_1d"] is None
        assert row["car_5d"] is None
        assert reopened.event_studies(["event-1"], as_of=LATER)[0]["car_1d"] == -0.03
        assert reopened.latest_iv("NUE", as_of=LATER)[0]["expiry"] == date(2025, 4, 17)
        assert reopened.latest_iv("NUE", as_of=datetime(2025, 4, 18, tzinfo=UTC)) == []
    finally:
        reopened.close()
