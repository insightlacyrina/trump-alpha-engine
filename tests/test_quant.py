from datetime import datetime, timedelta

import httpx
import pytest

from common.models import Strategy, Trade
from quant import AlpacaIEXQuotes, QuantEngine
from quant.analytics import accumulated_abnormal_return, chase_flags, snapshot
from quant.calendar import SessionClock
from storage.market import MarketStore


def utc(value: str):
    return datetime.fromisoformat(value + "+00:00")


def bar(symbol, stamp, close, volume=10):
    return {
        "symbol": symbol,
        "timestamp": stamp,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": volume,
    }


class FixtureMarket:
    source_name = "Synthetic prices for quant tests"

    def __init__(self, rows):
        self.rows = rows

    async def bars(self, symbols, start, end, *, extended=False):
        # Deliberately disregard cutoffs to verify defense against adapter lookahead.
        return [row for row in self.rows if row["symbol"] in symbols]


@pytest.fixture
def store(tmp_path):
    market = MarketStore(tmp_path / "market.duckdb")
    yield market
    market.close()


def test_market_clock_carries_hour_over_early_close_and_weekend():
    clock = SessionClock()
    entry = utc("2025-11-28T17:45:00")  # 12:45 ET on the NYSE's day-after-Thanksgiving half day.
    due = clock.due_times(entry, completed_bar=True)
    assert due == {
        "1h": utc("2025-12-01T15:15:00"),
        "1d": utc("2025-12-01T17:45:00"),
        "5d": utc("2025-12-05T17:45:00"),
    }
    assert clock.next_entry(utc("2025-11-28T18:00:00")) == utc("2025-12-01T14:35:00")
    assert clock.next_entry(utc("2025-11-27T13:00:00")) == utc("2025-11-28T14:35:00")


def test_chase_is_directional_uses_same_time_volume_and_ignores_future():
    previous_close = utc("2025-12-05T21:00:00")
    as_of = utc("2025-12-08T15:01:00")
    rows = [bar("F", previous_close, 100)]
    for day in (3, 4, 5, 8):
        for minute in (40, 45, 50, 55):
            price = 103 if day == 8 and minute == 55 else 100
            v = 40 if day == 8 else 10
            rows.append(bar("F", utc(f"2025-12-{day:02d}T14:{minute}:00"), price, v))
    rows.append(bar("F", utc("2025-12-08T15:05:00"), 200))
    result = snapshot(rows, previous_close, as_of)
    assert result["close"] == 103
    assert result["move_15m_pct"] == pytest.approx(3)
    assert result["move_day_pct"] == pytest.approx(3)
    assert result["volume_15m_ratio"] == 4
    assert chase_flags(result, "long", 2, 4, 2) == ["CHASE_RISK"]
    assert chase_flags(result, "short", 2, 4, 2) == []
    stale = snapshot(rows, previous_close, as_of + timedelta(hours=1))
    assert chase_flags(stale, "long", 2, 4, 2) == ["MARKET_DATA_UNAVAILABLE"]


@pytest.mark.asyncio
async def test_alpaca_book_is_iex_and_bounded_to_request_cutoff():
    calls = []
    cutoff = utc("2025-12-08T15:00:00")
    before = {"t": "2025-12-08T14:59:59.999000001Z", "bp": 11.09, "ap": 11.10, "bs": 300, "as": 100}

    def provider(request):
        calls.append(request.url.path)
        assert request.url.host == "data.alpaca.markets"
        assert request.url.params["feed"] == "iex"
        assert request.headers["APCA-API-KEY-ID"] == "test-key"
        if request.url.path.endswith("/latest"):
            after = {**before, "t": "2025-12-08T15:00:01Z", "bp": 12.00, "ap": 12.02}
            return httpx.Response(200, json={"quotes": {"F": after, "SPY": before}})
        assert request.url.params["symbols"] == "F"
        assert request.url.params["end"] == cutoff.isoformat()
        return httpx.Response(200, json={"quotes": {"F": [before]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        results = await AlpacaIEXQuotes(client, "test-key", "test-secret").best_quotes(["F", "SPY"], cutoff)
    assert calls == ["/v2/stocks/quotes/latest", "/v2/stocks/quotes"]
    assert results["F"]["ask"] == 11.10
    assert results["SPY"]["status"] == "available"


def _strategy():
    return Strategy(
        summary="Test exposure",
        rhetoric_probability=0.15,
        implementation_probability=0.80,
        implementation_reason="Test reason",
        bull_case="Test bull case",
        bear_case="Test bear case",
        falsifiers=["Test withdrawal"],
        trades=[
            Trade(
                ticker="F",
                direction="long",
                exposure="direct",
                horizon="1d",
                stop_loss_pct=2.0,
                rationale="Test thesis",
                invalidation="Test withdrawal",
            )
        ],
    )


@pytest.mark.asyncio
async def test_paper_catches_up_and_replay_cannot_change_entry_or_checks(store):
    occurred = utc("2025-12-08T14:52:00")
    times = [
        utc("2025-12-05T21:00:00"),
        utc("2025-12-08T14:50:00"),
        utc("2025-12-08T14:55:00"),
        utc("2025-12-08T15:55:00"),
        utc("2025-12-09T14:55:00"),
        utc("2025-12-15T14:55:00"),
    ]
    rows = [bar("F", at, price) for at, price in zip(times, (99, 100, 101, 104, 102, 98), strict=True)]
    rows.extend(bar("SPY", at, price) for at, price in zip(times, (99, 100, 100, 101, 102, 102), strict=True))
    engine = QuantEngine(FixtureMarket(rows), store)
    trade = await engine.record("event", _strategy(), as_of=occurred)
    assert trade["signals"][0]["quote"]["close"] == 100
    assert store.list_paper_signals()[0].get("entry_price") is None
    assert await engine.observe_due(now=occurred) == 0

    assert await engine.observe_due(now=utc("2025-12-15T15:00:00")) == 3
    saved = store.list_paper_signals()[0]
    observations = {row["horizon"]: row for row in store.list_paper_observations()}
    assert saved["entry_price"] == 101
    assert saved["entry_at"] == times[2]
    assert saved["done"]
    assert observations["1h"]["gross_return"] == pytest.approx(104 / 101 - 1)
    assert observations["5d"]["abnormal_return"] == pytest.approx(98 / 101 - 1.02)
    assert await engine.observe_due(now=utc("2025-12-15T16:00:00")) == 0

    replay = await engine.record("event", _strategy(), as_of=utc("2025-12-15T16:00:00"))
    assert replay == trade
    assert len(store.list_paper_signals()) == 1
    stats = engine.performance()
    assert stats["signals"] == 1 and stats["observations"] == 3
    assert stats["proposed_horizon"]["win_rate"] == 1
    assert stats["by_horizon"]["5d"]["max_drawdown"] is None
    assert stats["by_horizon"]["5d"]["mean_signal_return"] == pytest.approx(98 / 101 - 1)


@pytest.mark.asyncio
async def test_research_car_accumulates_observed_excess_returns_and_is_asof_masked(store):
    occurred = utc("2025-12-08T14:52:00")
    times = [utc(v) for v in ("2025-12-08T14:50:00", "2025-12-08T14:55:00", "2025-12-08T15:55:00")]
    pairs = [(100, 100), (102, 101), (105, 102)]
    rows = [
        bar(symbol, at, prices[i])
        for at, prices in zip(times, pairs, strict=True)
        for i, symbol in enumerate(("F", "SPY"))
    ]
    engine = QuantEngine(FixtureMarket(rows), store)
    await engine.schedule_event_study("analog", ["F"], occurred, tags=["trade"])
    await engine.observe_due(now=utc("2025-12-08T15:54:00"))
    assert store.event_studies(["analog"]) == []

    latest = utc("2025-12-08T16:10:00")
    await engine.observe_due(now=latest)
    assert store.event_studies(["analog"], as_of=utc("2025-12-08T16:09:00")) == []
    row = store.event_studies(["analog"], as_of=latest)[0]
    expected = (102 / 100 - 101 / 100) + (105 / 102 - 102 / 101)
    assert row["car_1h"] == pytest.approx(expected)
    assert accumulated_abnormal_return(pairs) == pytest.approx(expected)
    assert row["car_1d"] is None and row["tags"] == ["trade"]

    found = await engine.record("later", _strategy(), as_of=latest, similar_event_ids=["analog"])
    stats = found["signals"][0]["historical_car"]["1h"]
    assert stats["n"] == 1 and stats["average_car"] == pytest.approx(expected)
    assert stats["win_rate_ci95"][0] < stats["directional_win_rate"]
