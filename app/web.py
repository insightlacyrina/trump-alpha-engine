from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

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


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(api: FastAPI):
        async with runtime(settings) as runner:
            api.state.runner = runner
            yield

    app = FastAPI(title="Trump Alpha Engine", version="0.1.0", lifespan=lifespan)
    app.mount("/assets", StaticFiles(directory=STATIC), name="assets")

    @app.get("/", include_in_schema=False)
    async def home() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/health")
    async def health(request: Request) -> dict:
        runner = request.app.state.runner
        return {"status": "degraded" if runner.problems else "ready", "bus": settings.bus_backend,
                "active_tasks": sum(not task.done() for task in runner.tasks), "problems": runner.problems.copy()}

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
