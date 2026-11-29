from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
from datetime import UTC, datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, StreamingResponse

from portfolio.service import PortfolioService

router = APIRouter()


def portfolio_from(request: Request) -> PortfolioService:
    owner = getattr(request.app.state, "runner", None)
    portfolio = owner.portfolio if owner is not None else getattr(request.app.state, "portfolio", None)
    if portfolio is None:
        raise HTTPException(status_code=404, detail="portfolio_disabled")
    return portfolio


def loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def control_access(request: Request, portfolio: PortfolioService) -> None:
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.url.netloc:
        raise HTTPException(status_code=403, detail="origin_not_allowed")
    expected = portfolio.settings.portfolio_control_token.get_secret_value()
    if expected:
        actual = request.headers.get("authorization", "")
        if not hmac.compare_digest(actual.encode(), f"Bearer {expected}".encode()):
            raise HTTPException(status_code=401, detail="control_token_required")
    else:
        remote = request.client.host if request.client else ""
        if not (loopback(remote) and loopback(request.url.hostname or "")):
            raise HTTPException(status_code=403, detail="portfolio_control_requires_loopback_or_token")


@router.get("/portfolio", include_in_schema=False)
async def portfolio_home() -> FileResponse:
    from app.web import STATIC

    return FileResponse(STATIC / "portfolio.html")


def snapshot(portfolio: PortfolioService) -> dict:
    from decimal import Decimal

    return jsonable_encoder(portfolio.dashboard(datetime.now(UTC)), custom_encoder={Decimal: str})


@router.get("/api/portfolio")
async def portfolio_dashboard(request: Request) -> dict:
    return snapshot(portfolio_from(request))


@router.get("/api/portfolio/stream")
async def stream(request: Request) -> StreamingResponse:
    portfolio = portfolio_from(request)

    async def events():
        latest = ""
        while not await request.is_disconnected():
            current = json.dumps(snapshot(portfolio), ensure_ascii=False, separators=(",", ":"))
            if current != latest:
                yield f"event: portfolio\ndata: {current}\n\n"
                latest = current
            else:
                yield ": heartbeat\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/portfolio/control/{action}")
async def control(request: Request, action: str) -> dict:
    portfolio = portfolio_from(request)
    control_access(request, portfolio)
    try:
        return portfolio.control(action)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
