from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from app.graph_pulse_web import router as graph_pulse_router
from app.portfolio_web import router as portfolio_router
from app.research_web import router as research_router
from app.runtime import runtime
from common.config import Settings
from common.models import RawEvent

STATIC = Path(__file__).parent / "static"
LOGGER = logging.getLogger(__name__)
_PUBLIC_PORTFOLIO_HEALTH = {
    "fx", "execution", "consumer", "backup", "corporate_actions", "research_registry", "stream",
    "quote_archive", "execution_archive", "subscriptions", "financing", "proposal_queue", "paper_reconciliation",
}


def portfolio_health(portfolio, enabled: bool) -> dict:
    last = getattr(portfolio, "last_execution_at", None)
    health = portfolio.health if portfolio else {}
    problems = {key: value.split(":", 1)[0] for key, value in health.items() if key in _PUBLIC_PORTFOLIO_HEALTH}
    if health.keys() - _PUBLIC_PORTFOLIO_HEALTH:
        problems["accounts"] = "execution_degraded"
    status = "disabled"
    if enabled:
        if portfolio is None or last is None:
            status = "starting"
        else:
            stale = datetime.now(UTC) - last > timedelta(seconds=30)
            status = "degraded" if stale or problems else "ready"
            if stale:
                problems["execution"] = "execution_stale"
    return {"portfolio_status": status, "portfolio_last_execution_at": last,
            "portfolio_tasks": sum(not task.done() for task in portfolio.tasks) if portfolio else 0,
            "portfolio_problems": problems}


class WebhookNews(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=500)
    text: str = Field(max_length=50_000)
    published_at: AwareDatetime
    url: str = Field(max_length=1500)
    topic: Literal["raw.social", "raw.media"] = "raw.media"


async def bounded_body(request: Request, limit: int = 96 * 1024) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(413, "Event exceeds the byte limit")
    return bytes(body)


def create_app(settings: Settings | None = None, *, portfolio_only: bool = False) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(api: FastAPI):
        if portfolio_only:
            from app.portfolio_runtime import portfolio_runtime

            async with portfolio_runtime(settings) as portfolio:
                api.state.portfolio = portfolio
                yield
            return
        async with runtime(settings) as runner:
            api.state.runner = runner
            yield

    app = FastAPI(title="Trump Alpha Engine", version="0.2.1", lifespan=lifespan)
    frontend = STATIC / "dist"
    frontend_assets = StaticFiles(directory=frontend / "assets", check_dir=False)

    @app.api_route("/assets/assets/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def frontend_file(request: Request, path: str) -> Response:
        return await frontend_assets.get_response(path, request.scope)

    app.mount("/assets", StaticFiles(directory=STATIC), name="assets")
    app.state.settings = settings
    app.include_router(portfolio_router)
    app.include_router(research_router)
    app.include_router(graph_pulse_router)

    @app.get("/legacy", include_in_schema=False)
    async def legacy_home() -> FileResponse:
        return FileResponse(STATIC / ("portfolio.html" if portfolio_only else "index.html"))

    @app.get("/legacy/portfolio", include_in_schema=False)
    async def legacy_portfolio() -> FileResponse:
        return FileResponse(STATIC / "portfolio.html")

    @app.get("/", include_in_schema=False, response_model=None)
    async def home() -> FileResponse | RedirectResponse:
        if not (frontend / "index.html").is_file():
            return await legacy_home()
        if portfolio_only:
            return RedirectResponse("/portfolio")
        return await frontend_view()

    @app.get("/portfolio", include_in_schema=False)
    async def portfolio_home() -> FileResponse:
        if not (frontend / "index.html").is_file():
            return await legacy_portfolio()
        return await frontend_view()

    @app.get("/lab", include_in_schema=False)
    @app.get("/settings", include_in_schema=False)
    async def frontend_view() -> FileResponse:
        index = frontend / "index.html"
        if not index.is_file():
            raise HTTPException(503, "Build the dashboard with `make frontend`")
        return FileResponse(index, headers={"Cache-Control": "no-cache"})

    @app.get("/api/settings/status")
    async def settings_status(request: Request) -> dict:
        runner = getattr(request.app.state, "runner", None)
        graph = {"status": "unavailable", "nodes": None, "edges": None}
        if runner is not None:
            try:
                policy_graph = runner.pipeline.graph
                nodes = await asyncio.to_thread(policy_graph.query, "MATCH (n) RETURN count(n) AS total")
                edges = await asyncio.to_thread(policy_graph.query, "MATCH ()-[e]->() RETURN count(e) AS total")
                graph = {"status": "ready", "nodes": nodes[0]["total"], "edges": edges[0]["total"]}
            except RuntimeError:
                LOGGER.warning("Kuzu status unavailable", exc_info=True)
        return {
            "mode": "portfolio_only" if portfolio_only else "full",
            "bus_backend": settings.bus_backend,
            "portfolio_enabled": portfolio_only or settings.portfolio_enabled,
            "control_token_required": bool(settings.portfolio_control_token.get_secret_value()),
            "risk": {
                "intraday_leverage": float(settings.portfolio_intraday_leverage)
                if settings.portfolio_leverage_enabled else 1,
                "overnight_leverage": float(settings.portfolio_overnight_leverage)
                if settings.portfolio_leverage_enabled else 1,
            },
            "graph": graph,
        }

    if portfolio_only:
        @app.get("/api/health")
        async def isolated_health(request: Request) -> dict:
            portfolio = request.app.state.portfolio
            book_health = portfolio_health(portfolio, True)
            return {"status": "ready" if book_health["portfolio_status"] == "ready" else "degraded",
                    "bus": settings.bus_backend, **book_health}
        return app

    @app.get("/api/health")
    async def health(request: Request) -> dict:
        runner = request.app.state.runner
        portfolio = runner.portfolio
        book_health = portfolio_health(portfolio, settings.portfolio_enabled)
        return {"status": "degraded" if runner.problems or book_health["portfolio_status"] in {"starting", "degraded"}
                else "ready", "bus": settings.bus_backend,
                "active_tasks": sum(not task.done() for task in runner.tasks), "problems": runner.problems.copy(),
                **book_health}

    @app.get("/api/dashboard")
    async def dashboard(request: Request) -> dict:
        return await request.app.state.runner.dashboard()

    @app.get("/api/paper")
    async def paper(request: Request, limit: int = 50) -> dict:
        if not 1 <= limit <= 500:
            raise HTTPException(422, "Limit must be between 1 and 500")
        store = request.app.state.runner.pipeline.quant.store
        return {"signals": store.list_paper_signals(limit), "observations": store.list_paper_observations(limit)}

    @app.post("/api/inbound/news", status_code=202)
    async def inbound(request: Request) -> dict:
        expected = settings.webhook_secret.get_secret_value().encode()
        if not expected:
            raise HTTPException(404)
        actual = request.headers.get("authorization", "").encode()
        if not hmac.compare_digest(actual, b"Bearer " + expected):
            raise HTTPException(401)
        body = await bounded_body(request)
        try:
            news = WebhookNews.model_validate_json(body)
            event = RawEvent(source="webhook", metadata={"local_only": True}, **news.model_dump())
        except ValidationError:
            raise HTTPException(422, "Invalid news event") from None
        runner = request.app.state.runner
        await runner.ingestor.publish(event)
        return {"id": event.id, "accepted": True}

    return app
