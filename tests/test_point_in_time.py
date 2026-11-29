from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from portfolio.quotes import Quote
from research.pit import Availability, PointInTimeStore

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
D = datetime(2025, 4, 2, 20, 30, tzinfo=UTC)
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)


def observed(when, *, publish=None, receive=None, data_version="source-v1", **more):
    return Availability(
        publish or when,
        receive or when,
        when,
        "federal_register",
        data_version,
        source_url="https://www.federalregister.gov/example",
        **more,
    )


def test_versions_prevent_lookahead_across_releases_receipts_and_signal_stages(tmp_path):
    path = tmp_path / "research.duckdb"
    with PointInTimeStore(path) as store:
        initial = observed(
            D + MINUTE * 3,
            publish=D,
            receive=D + MINUTE * 2,
            event_at=D - MINUTE,
            signal_at=D + MINUTE * 3,
            model_version="policy-classifier-v1",
        )
        first = store.put_version("events", "eo-14257", {"rate": 10, "reasons": ["trade"]}, initial)
        assert store.put_version("events", "eo-14257", {"reasons": ["trade"], "rate": 10}, initial) == first
        correction = observed(D + MINUTE * 10, publish=D + MINUTE * 6, data_version="source-v2")
        second = store.put_version(
            "events",
            "eo-14257",
            {"rate": 15},
            correction,
            effective_at=D,
            supersedes=first.version_id,
        )
        with pytest.raises(ValueError, match="same effective and availability"):
            store.put_version("events", "eo-14257", {"rate": 99}, correction, effective_at=D)
        assert store.as_of("events", "eo-14257", D + MINUTE * 2) is None
        assert store.as_of("events", "eo-14257", D + MINUTE * 3) == first
        assert store.as_of("events", "eo-14257", D + MINUTE * 7) == first
    with PointInTimeStore(path) as store:
        assert store.as_of("events", "eo-14257", D + MINUTE * 10) == second
        assert store.version(first.version_id) == first
        assert store.scan_as_of("events", D + MINUTE * 20, keys=[]) == []
        assert store.scan_as_of("events", D + MINUTE * 20, keys=["other", "eo-14257"]) == [second]
    with pytest.raises(ValueError, match="precedes"):
        observed(D, receive=D + MINUTE)
    with pytest.raises(ValueError, match="precedes"):
        observed(D, fill_at=D + SECOND)
    with pytest.raises(ValueError, match="chronological"):
        observed(D, signal_at=D, order_at=D - SECOND)
    with pytest.raises(ValueError, match="timezone"):
        observed(D.replace(tzinfo=None))


def test_graph_requires_both_known_and_effective_and_tombstones_do_not_resurrect(tmp_path):
    with PointInTimeStore(tmp_path / "research.duckdb") as store:
        original = store.put_relation(
            "tariffs",
            "IMPACTS",
            "steel",
            {"direction": "positive"},
            observed(D),
        )
        revised = store.put_relation(
            "tariffs",
            "IMPACTS",
            "steel",
            {"direction": "mixed"},
            observed(D + MINUTE),
            effective_at=D + 5 * MINUTE,
            supersedes=original.version_id,
        )
        invalidated = store.put_relation(
            "tariffs",
            "IMPACTS",
            "steel",
            {},
            observed(D + MINUTE * 8),
            active=False,
            effective_at=D + 7 * MINUTE,
            supersedes=revised.version_id,
        )
        assert store.relations_as_of(D - SECOND) == []
        assert store.relations_as_of(D + MINUTE * 2, source="tariffs") == [original]
        assert store.relations_as_of(D + MINUTE * 2, effective_at=D + MINUTE * 6) == [revised]
        assert store.relations_as_of(D + MINUTE * 7, relation="IMPACTS") == [revised]
        assert store.relations_as_of(D + MINUTE * 8) == []
        assert store.version(invalidated.version_id).deleted is True


def test_quote_late_revision_and_exchange_nanoseconds_survive_parquet_roundtrip(tmp_path):
    ns = (D - EPOCH).days * 86_400_000_000_000 + (D - EPOCH).seconds * 1_000_000_000
    q1 = Quote(
        "SPY",
        D,
        500.0,
        500.2,
        "alpaca_ws",
        "iex",
        True,
        2,
        D + SECOND,
        10,
        12,
        ("R",),
        "2025-04-02T20:30:00.000000001Z",
        ns + 1,
    )
    q2 = replace(q1, timestamp_ns=ns + 2, received_at=D + 2 * SECOND, bid=499.9)
    correction = replace(q1, bid=499.5, received_at=D + 6 * SECOND)
    late = replace(q2, ask=500.4, received_at=D + 8 * SECOND)
    with PointInTimeStore() as store:
        first = store.put_quote(q1)
        assert store.put_quotes([q1, q2, correction, late]) == 3
        assert store.quotes_as_of(D) == []
        assert store.quotes_as_of(D + 2 * SECOND, symbols=["spy"])[0] == first
        found = store.quotes_as_of(D + 6 * SECOND)
        assert [quote.timestamp_ns for quote in found] == [ns + 1, ns + 2]
        assert [quote.bid for quote in found] == [499.5, 499.9]
        assert store.quotes_as_of(D + 6 * SECOND, latest_only=True) == [found[-1]]
        assert store.quote_versions(D + 6 * SECOND)[0] == first
        assert store.quotes_as_of(D + 6 * SECOND, symbols=[]) == []
        snapshot = store.export_quotes_parquet(
            tmp_path / "quotes'archive" / "day.parquet",
            D,
            D + MINUTE,
            as_of=D + 6 * SECOND,
        )
        assert snapshot.rows == 3
        with pytest.raises(FileExistsError):
            store.export_quotes_parquet(snapshot.path, D, D + MINUTE, as_of=D + MINUTE)
    with PointInTimeStore() as target:
        assert target.import_quotes_parquet(snapshot.path, sha256=snapshot.sha256) == 3
        assert target.import_quotes_parquet(snapshot.path, sha256=snapshot.sha256) == 0
        assert target.quotes_as_of(D + SECOND) == [first]
        assert target.quotes_as_of(D + MINUTE) == found
        with pytest.raises(ValueError, match="SHA-256"):
            target.import_quotes_parquet(snapshot.path, sha256="00" * 32)
