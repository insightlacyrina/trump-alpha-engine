from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from app.portfolio_web import router as portfolio_router
from app.research_web import router as research_router
from app.runtime import runtime
from common.config import Settings
from common.models import RawEvent

STATIC = Path(__file__).parent / "static"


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

    app = FastAPI(title="Trump Alpha Engine", version="0.2.0", lifespan=lifespan)
    app.mount("/assets", StaticFiles(directory=STATIC), name="assets")
    app.state.settings = settings
    app.include_router(portfolio_router)
    app.include_router(research_router)

    if portfolio_only:
        @app.get("/", include_in_schema=False)
        async def portfolio_index() -> FileResponse:
            return FileResponse(STATIC / "portfolio.html")

        @app.get("/api/health")
        async def isolated_health(request: Request) -> dict:
            portfolio = request.app.state.portfolio
            return {"status": "degraded" if portfolio.health else "ready", "bus": settings.bus_backend,
                    "portfolio_tasks": sum(not task.done() for task in portfolio.tasks),
                    "portfolio_problems": portfolio.health.copy()}
        return app

    @app.get("/", include_in_schema=False)
    async def home() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/health")
    async def health(request: Request) -> dict:
        runner = request.app.state.runner
        portfolio = runner.portfolio
        return {"status": "degraded" if runner.problems else "ready", "bus": settings.bus_backend,
                "active_tasks": sum(not task.done() for task in runner.tasks), "problems": runner.problems.copy(),
                "portfolio_tasks": sum(not task.done() for task in portfolio.tasks) if portfolio else 0,
                "portfolio_problems": portfolio.health.copy() if portfolio else {}}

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
        await runner.bus.publish(event.topic, event.id, event.model_dump(mode="json"))
        return {"id": event.id, "accepted": True}

    return app
