from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from sqlite3 import OperationalError
from types import SimpleNamespace

import httpx

from app import web
from app.state import State
from common.config import Settings
from common.models import RawEvent
from storage.graph import PolicyGraph
from storage.market import MarketStore


async def test_portfolio_read_access_and_unavailable_snapshot_are_explicit():
    config = Settings(_env_file=None, portfolio_control_token="fixture-private")
    app = web.create_app(config, portfolio_only=True)
    portfolio = SimpleNamespace(settings=config, dashboard=lambda _: {"accounts": []})
    app.state.portfolio = portfolio
    token = {"Authorization": "Bearer fixture-private"}
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 32100))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        for route in ("/api/portfolio", "/api/portfolio/stream", "/api/portfolio/risk/A/buying-power?symbol=SPY&sector=index"):
            assert (await client.get(route)).status_code == 401
        assert (await client.get("/api/portfolio", params={"token": "fixture-private"})).status_code == 401
        assert (await client.get("/api/portfolio", headers={**token, "Origin": "https://elsewhere.test"})).status_code == 403
        response = await client.get("/api/portfolio", headers=token)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"

        def broken(_):
            raise OperationalError("database path must remain private")

        portfolio.dashboard = broken
        for route in ("/api/portfolio", "/api/portfolio/stream"):
            response = await client.get(route, headers=token)
            assert response.status_code == 503 and response.json() == {"detail": "portfolio_snapshot_unavailable"}

        portfolio.settings = Settings(_env_file=None)
        portfolio.dashboard = lambda _: {"accounts": []}
        assert (await client.get("/api/portfolio")).status_code == 200
        assert (await client.get("/api/portfolio", headers={"X-Forwarded-For": "192.0.2.8"})).status_code == 403


def test_public_health_surfaces_stale_subsystem_without_leaking_positions():
    sample = SimpleNamespace(tasks=[], health={"subscriptions": "unsubscribed_holdings:HIDDEN", "A": "OSError"},
                             last_execution_at=datetime.now(UTC) - timedelta(minutes=2))
    health = web.portfolio_health(sample, True)
    assert health["portfolio_status"] == "degraded"
    assert health["portfolio_problems"] == {
        "subscriptions": "unsubscribed_holdings", "execution": "execution_stale", "accounts": "execution_degraded",
    }


async def test_pulse_uses_persisted_proposal_and_kuzu_after_delivery(tmp_path, monkeypatch):
    now = datetime.now(UTC) - timedelta(minutes=5)
    event = RawEvent(
        id="tariff-pulse", source="fixture", topic="raw.policy", title="Tariff policy memo",
        url="https://www.federalregister.gov/documents/tariff-fixture", published_at=now,
    )
    with (
        closing(State(tmp_path / "workflow.sqlite3")) as state,
        closing(PolicyGraph()) as graph,
        closing(MarketStore()) as store,
    ):
        app = web.create_app()
        app.state.runner = SimpleNamespace(
            state=state, pipeline=SimpleNamespace(graph=graph, quant=SimpleNamespace(store=store)),
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            empty = (await client.get("/api/graph/pulse")).json()
            assert empty["mode"] == "live"
            assert empty["center_event"] is None
            assert empty["kpis"]["active_proposals_count"] == 0

            state.accept(event, now)
            state.screen(event, {"priority": "P0", "score": .9, "themes": ["tariffs"]}, now, 0, True)
            state.finish(event.id, now + timedelta(milliseconds=142), {
                "strategy": {"summary": "Steel exposure", "implementation_probability": .83,
                             "trades": [{"ticker": "NUE", "direction": "long", "horizon": "1d"}]},
                "execution_event": {"exposures": [
                    {"ticker": "NUE", "sector": "steel", "weight": .75, "direction": "positive"},
                ]},
                "quant": {"signals": [
                    {"ticker": "NUE", "signal_id": "nue-1d", "quote": {"move_15m_pct": .52}},
                ]},
            })
            outbox = next(row for row in state.outgoing(now) if row["topic"] == "trade.proposals")
            assert json.loads(outbox["payload"])["strategy"]["trades"][0]["ticker"] == "NUE"
            state.acknowledge(outbox, now, True)
            store.put_paper_signal({"signal_id": "nue-1d", "ticker": "NUE", "horizon": "1d", "issued_at": now})
            store.put_paper_observation({
                "signal_id": "nue-1d", "horizon": "1d", "observed_at": now + timedelta(minutes=1),
                "gross_return": .012,
            })
            store.put_paper_observation({
                "signal_id": "nue-1d", "horizon": "1h", "observed_at": now + timedelta(minutes=1),
                "gross_return": -.003,
            })

            live = (await client.get("/api/graph/pulse")).json()
            assert live["mode"] == "live"
            assert live["center_event"]["id"] == event.id
            assert live["center_event"]["source_url"] == event.url
            assert {node["id"] for node in live["industries"]} == {"steel", "autos", "retail"}
            assert live["proposals"] == [{
                "id": "nue-1d", "ticker": "NUE", "industry_id": "steel", "direction": "long",
                "delta_pct": .52, "confidence": .83, "scheme_id": None, "experiment_id": None,
            }]
            assert live["kpis"] == {
                "trigger_rate_pct": 100, "win_rate_30d_pct": 100, "sync_latency_ms": 142, "active_proposals_count": 1,
            }

            def unavailable(_):
                raise RuntimeError("Kuzu read failed")

            monkeypatch.setattr(graph, "two_hop", unavailable)
            degraded = (await client.get("/api/graph/pulse")).json()
            assert degraded["mode"] == "degraded"
            assert [node["id"] for node in degraded["industries"]] == ["steel"]
            assert degraded["proposals"] == live["proposals"]

            demonstration = (await client.get("/api/graph/pulse?demo=1")).json()
            assert demonstration["mode"] == "demo"
            assert demonstration["center_event"]["id"] == "P-204"


async def test_spa_and_legacy_have_independent_routes(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("legacy home")
    (tmp_path / "portfolio.html").write_text("legacy portfolio")
    (tmp_path / "portfolio.css").write_text("/* portfolio */")
    assets = tmp_path / "dist" / "assets"
    monkeypatch.setattr(web, "STATIC", tmp_path)

    app = web.create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/")).text == "legacy home"
        assert (await client.get("/portfolio")).text == "legacy portfolio"
        assert (await client.get("/lab")).status_code == 503
        assert (await client.get("/assets/assets/index-fixture.js")).status_code == 404

        assets.mkdir(parents=True)
        (assets.parent / "index.html").write_text("frontend index")
        (assets / "index-fixture.js").write_text("// Vite asset")
        for path in ("/", "/portfolio", "/lab", "/settings"):
            response = await client.get(path)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-cache"
            assert response.text == "frontend index"
        assert (await client.get("/legacy")).text == "legacy home"
        assert (await client.get("/legacy/portfolio")).text == "legacy portfolio"
        assert (await client.get("/assets/portfolio.css")).text == "/* portfolio */"
        assert (await client.get("/assets/assets/index-fixture.js")).text == "// Vite asset"
        assert (await client.get("/api/unknown")).status_code == 404
