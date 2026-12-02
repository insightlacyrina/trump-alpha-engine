from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.dry_run import run_dry_run
from common.config import Settings
from portfolio.replay import execution_config, execution_config_hash
from quant.calendar import SessionClock
from research.replay import portfolio_replay


def at(value: str):
    return datetime.fromisoformat(value + "+00:00")


BASE = at("2025-04-04T15:18:00")


def quote(symbol, at, *, price=100.0, received=None, available=None):
    return {
        "ticker": symbol,
        "timestamp": at,
        "received_at": received or at,
        "available_at": available or at,
        "bid": price,
        "ask": price,
        "bid_size": 100,
        "ask_size": 100,
        "source": "alpaca_ws",
        "feed": "iex",
        "realtime": True,
        "conditions": ["R"],
    }


def dataset(start, end, *, quotes=(), events=(), actions=()):
    return {
        "mode": "offline_fixture",
        "data_version": "replay-clock-v1",
        "end_at": end,
        "quotes": list(quotes),
        "events": list(events),
        "corporate_actions": list(actions),
        "fx": [
            {
                "available_at": start,
                "observed_at": start - timedelta(days=1),
                "rate": "7.2",
                "url": "https://example.org/fx",
                "source": "offline_fixture",
            }
        ],
    }


def test_replay_boundaries_capture_early_close_holiday_weekend_and_dst():
    clock = SessionClock()
    thanksgiving = clock.replay_boundaries(at("2025-11-27T00:00:00"), at("2025-11-29T13:00:00"))
    assert at("2025-11-27T05:00:00") in thanksgiving
    assert at("2025-11-27T14:30:00") not in thanksgiving
    for hour in ("09:00:00", "14:30:00", "17:30:00", "17:45:00", "17:55:00", "18:00:00", "22:00:00"):
        assert at(f"2025-11-28T{hour}") in thanksgiving
    assert at("2025-11-29T05:00:00") in thanksgiving
    assert at("2025-11-29T09:00:00") not in thanksgiving
    spring = clock.replay_boundaries(at("2026-03-06T00:00:00"), at("2026-03-09T14:00:00"))
    assert at("2026-03-06T14:30:00") in spring
    assert at("2026-03-08T05:00:00") in spring
    assert at("2026-03-09T04:00:00") in spring
    assert at("2026-03-09T13:30:00") in spring


async def test_sparse_replay_expires_unfilled_order_without_inventing_a_quote():
    policy = (await run_dry_run())["result"]
    tape = [quote(symbol, BASE) for symbol in ("SLX", "SPY", "QQQ")]
    # The next market update is disclosed late and is stale on availability.
    future = BASE + timedelta(milliseconds=600)
    tape.append(quote("SLX", future, available=future + timedelta(seconds=6)))
    proposal = {"available_at": BASE, "event_id": policy["execution_event"]["event_id"], "payload": policy}
    report = await portfolio_replay(
        dataset(BASE, BASE + timedelta(minutes=3), quotes=tape, events=[proposal]), block_chase_risk=False
    )
    alpha = [row for row in report["report"]["orders"] if row["account_id"] == "A:fixture"]
    assert alpha and all(row["status"] == "expired" for row in alpha)
    assert all(row["updated_at"] == BASE + timedelta(minutes=2) for row in alpha)
    assert not any(row["account_id"] == "A:fixture" for row in report["report"]["fills"])
    assert report["clock_steps"] < 15


async def test_replay_marks_at_actual_half_day_close_if_observation_is_fresh():
    close = at("2025-11-28T18:00:00")
    start = close - timedelta(seconds=2)
    tape = [quote("SPY", start), quote("SPY", close - timedelta(seconds=1))]
    result = await portfolio_replay(dataset(start, close, quotes=tape), slippage_bps=Decimal(0))
    benchmark = next(row for row in result["report"]["accounts"] if row["code"] == "D")
    assert benchmark["fills"] == 1
    assert benchmark["mark"]["at"] == close
    assert result["report"]["execution"]["D"]["risk"]["D:fixture"]["phase"] == "after_close"


async def test_corporate_action_is_applied_only_after_historic_availability():
    announced = at("2025-04-07T16:00:00")
    tape = [quote("SPY", BASE), quote("SPY", BASE + timedelta(seconds=1))]
    actions = [
        {
            "kind": "forward_splits",
            "available_at": announced,
            "received_at": announced - timedelta(seconds=1),
            "source": "offline_fixture",
            "payload": {
                "id": "split-deterministic",
                "symbol": "SPY",
                "ex_date": "2025-04-07",
                "new_rate": "2",
                "old_rate": "1",
            },
        }
    ]
    data = dataset(BASE, announced, quotes=tape, actions=actions)
    before = await portfolio_replay(
        {**data, "end_at": announced - timedelta(seconds=1)}, slippage_bps=Decimal(0)
    )
    after = await portfolio_replay(data, slippage_bps=Decimal(0))

    def holding(value):
        return next(p for p in value["report"]["positions"] if p["account_id"] == "D:fixture")

    assert holding(after)["quantity"] == holding(before)["quantity"] * 2
    assert holding(after)["average_cost"] == holding(before)["average_cost"] / 2
    assert after == await portfolio_replay({**data, "quotes": list(reversed(tape))}, slippage_bps=Decimal(0))


async def test_holding_timer_runs_even_without_market_input_at_deadline():
    policy = (await run_dry_run())["result"]
    proposal = {"available_at": BASE, "event_id": policy["execution_event"]["event_id"], "payload": policy}
    tape = [
        quote(symbol, moment)
        for moment in (BASE, BASE + timedelta(seconds=1))
        for symbol in ("SLX", "SPY", "QQQ")
    ]
    deadline = SessionClock().due_times(BASE)["1d"]
    result = await portfolio_replay(
        dataset(BASE, deadline, quotes=tape, events=[proposal]), block_chase_risk=False
    )
    held = [row for row in result["report"]["positions"] if row["account_id"] == "A:fixture"]
    assert held and held[0]["quantity"] > 0
    deferred = [
        row
        for row in result["report"]["risk_events"]
        if row["account_id"] == "A:fixture" and row["details"].get("reason") == "holding_horizon_deferred"
    ]
    assert deferred and deferred[0]["at"] == deadline
    assert all(fill["at"] < deadline for fill in result["report"]["fills"])


async def test_weekend_financing_settles_without_weekend_market_records():
    saturday = at("2025-04-05T04:00:00")
    monday = at("2025-04-07T04:00:00")
    tape = [quote("SPY", BASE), quote("SPY", BASE + timedelta(seconds=1))]
    before = await portfolio_replay(dataset(BASE, saturday, quotes=tape), slippage_bps=Decimal(0))
    after = await portfolio_replay(dataset(BASE, monday, quotes=tape), slippage_bps=Decimal(0))

    def interest(report):
        book = next(row for row in report["report"]["accounts"] if row["code"] == "MKT2")
        assert book["fills"] == 1
        return book["costs"]["margin_interest_usd"]

    assert 0 < interest(before) < interest(after)
    assert all(fill["at"] < saturday for fill in after["report"]["fills"])
    assert after["clock_steps"] < 20


async def test_replay_marks_missing_spy_coverage_and_honors_same_receipt_revisions():
    opening = at("2025-11-28T14:30:00")
    close = at("2025-11-28T18:00:00")
    market = close - timedelta(seconds=2)
    end = close + timedelta(seconds=1)
    initial = quote("SPY", market)
    withdrawal = {**initial, "bid_size": 0, "available_at": close - timedelta(seconds=1)}
    revised_after_close = {**initial, "bid": 99.9, "available_at": end}
    delayed_open = {**quote("SPY", opening), "source": "alpaca_rest"}
    wrong_feed = {**quote("SPY", opening), "feed": "sip"}
    tape = [wrong_feed, delayed_open, initial, withdrawal, revised_after_close]
    result = await portfolio_replay(dataset(opening, end, quotes=tape))
    summary = result["market_coverage"]["benchmarks"]
    assert summary["SPY"]["status"] == "partial_session_coverage"
    assert summary["SPY"]["websocket_revisions"] == 3
    assert summary["SPY"]["fresh_on_availability"] == 2
    assert [row["quote_at"] for row in summary["SPY"]["anchors"]] == [None, None]
    assert summary["QQQ"]["status"] == "missing_executable_bbo"
    assert all(row["account_id"] != "D:fixture" for row in result["report"]["fills"])

    # A correction after close cannot revise the benchmark coverage already available at close.
    without_withdrawal = await portfolio_replay(dataset(opening, end, quotes=[initial, revised_after_close]))
    anchors = without_withdrawal["market_coverage"]["benchmarks"]["SPY"]["anchors"]
    assert [row["quote_at"] for row in anchors] == [None, market]
    assert result == await portfolio_replay(dataset(opening, end, quotes=list(reversed(tape))))


async def test_replay_reuses_frozen_live_settings_and_ignores_ambient_config(monkeypatch):
    live = Settings.model_construct(
        portfolio_close_assessment_minutes=40,
        portfolio_slippage_bps=Decimal(9),
        portfolio_execution_delay_ms=700,
    )
    config = execution_config(live)
    assert "portfolio_control_token" not in config and "gemini_api_key" not in config
    monkeypatch.setenv("PORTFOLIO_EXECUTION_DELAY_MS", "20000")
    data = dataset(BASE, BASE + timedelta(seconds=1), quotes=[quote("SPY", BASE)])
    first = await portfolio_replay({**data, "execution_config": config})
    assert first["execution_latency_ms"] == 700 and first["slippage_bps"] == Decimal(9)
    assert first["execution_config_sha256"] == execution_config_hash(config)
    assert first["execution_config"]["portfolio_close_assessment_minutes"] == 40
    changed = await portfolio_replay({**data, "execution_config": config}, latency_ms=701)
    assert first["execution_config_sha256"] != changed["execution_config_sha256"]
    with pytest.raises(ValueError, match="only accepts"):
        await portfolio_replay({**data, "execution_config": {"portfolio_paper_enabled": True}})


async def test_replay_does_not_construct_historical_receipt_from_exchange_timestamp():
    incomplete = quote("SPY", BASE)
    del incomplete["received_at"]
    data = dataset(BASE, BASE + timedelta(seconds=1), quotes=[incomplete])
    with pytest.raises(ValueError, match="recorded quote receipt time"):
        await portfolio_replay({**data, "mode": "historical_modern_llm"})
