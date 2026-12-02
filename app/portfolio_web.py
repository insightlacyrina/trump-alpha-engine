from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import sqlite3
from datetime import UTC, datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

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
    if origin:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            raise HTTPException(status_code=403, detail="origin_not_allowed") from None
        if (parsed.scheme, parsed.netloc) != (request.url.scheme, request.url.netloc):
            raise HTTPException(status_code=403, detail="origin_not_allowed")
    expected = portfolio.settings.portfolio_control_token.get_secret_value()
    if expected:
        actual = request.headers.get("authorization", "")
        if not hmac.compare_digest(actual.encode(), f"Bearer {expected}".encode()):
            raise HTTPException(status_code=401, detail="control_token_required")
    else:
        remote = request.client.host if request.client else ""
        forwarded = any(key in request.headers for key in ("forwarded", "x-forwarded-for", "x-forwarded-host"))
        if forwarded or not (loopback(remote) and loopback(request.url.hostname or "")):
            raise HTTPException(status_code=403, detail="portfolio_control_requires_loopback_or_token")


def snapshot(portfolio: PortfolioService) -> dict:
    from decimal import Decimal

    try:
        return jsonable_encoder(portfolio.dashboard(datetime.now(UTC)), custom_encoder={Decimal: str})
    except (sqlite3.Error, RuntimeError):
        raise HTTPException(503, detail="portfolio_snapshot_unavailable") from None


@router.get("/api/portfolio")
async def portfolio_dashboard(request: Request):
    portfolio = portfolio_from(request)
    control_access(request, portfolio)
    return JSONResponse(snapshot(portfolio), headers={"Cache-Control": "no-store"})


@router.get("/api/portfolio/stream")
async def stream(request: Request) -> StreamingResponse:
    portfolio = portfolio_from(request)
    control_access(request, portfolio)
    first = snapshot(portfolio)

    async def events():
        latest = json.dumps(first, ensure_ascii=False, separators=(",", ":"))
        yield f"event: portfolio\ndata: {latest}\n\n"
        while not await request.is_disconnected():
            await asyncio.sleep(2)
            try:
                current = json.dumps(snapshot(portfolio), ensure_ascii=False, separators=(",", ":"))
            except HTTPException:
                yield 'event: portfolio_error\ndata: {"detail":"portfolio_snapshot_unavailable"}\n\n'
                return
            if current != latest:
                yield f"event: portfolio\ndata: {current}\n\n"
                latest = current
            else:
                yield ": heartbeat\n\n"

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/api/portfolio/control/{action}")
async def control(request: Request, action: str) -> dict:
    portfolio = portfolio_from(request)
    control_access(request, portfolio)
    try:
        return portfolio.control(action)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


class RecoveryReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reviewer: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=6, max_length=300)


@router.post("/api/portfolio/risk/{account_id}/{operation}")
async def approve_recovery(request: Request, account_id: str, operation: str, review: RecoveryReview) -> dict:
    portfolio = portfolio_from(request)
    control_access(request, portfolio)
    if operation not in {"approve", "retire"}:
        raise HTTPException(404, detail="unknown_risk_operation")
    expected = portfolio.settings.portfolio_risk_approval_token.get_secret_value()
    approval = request.headers.get("x-risk-approval-token", "")
    if not expected or not hmac.compare_digest(approval.encode(), expected.encode()):
        raise HTTPException(403, detail="risk_approval_token_required")
    try:
        return portfolio.approve_recovery(account_id, review.reviewer, review.reason, datetime.now(UTC),
                                          retire=operation == "retire")
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from None


@router.get("/api/portfolio/risk/{account_id}/buying-power")
async def buying_power(request: Request, account_id: str, symbol: str, sector: str) -> dict:
    from dataclasses import asdict
    from decimal import Decimal

    from portfolio.engine import SUPPORTED_SYMBOL

    portfolio = portfolio_from(request)
    control_access(request, portfolio)
    if not SUPPORTED_SYMBOL.fullmatch(symbol) or not sector or len(sector) > 100:
        raise HTTPException(422, detail="invalid_symbol_or_sector")
    code = account_id if account_id.startswith("SHADOW:") else account_id.split(":", 1)[0]
    engine = portfolio.engines.get(code)
    if engine is None:
        raise HTTPException(404, detail="unknown_account")
    try:
        result = await engine.buying_power(account_id, symbol, sector, datetime.now(UTC))
    except KeyError:
        raise HTTPException(404, detail="unknown_account") from None
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, detail=str(exc)) from None
    return jsonable_encoder(asdict(result), custom_encoder={Decimal: str})
