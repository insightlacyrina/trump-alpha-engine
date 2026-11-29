from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Request

from research.registry import Registry

router = APIRouter()


@router.get("/api/research")
async def research_overview(request: Request) -> dict:
    root = request.app.state.settings.data_dir
    registry_path = root / "research_registry.sqlite3"
    registry_status = {"champion": None, "candidates": [], "audit": []}
    if registry_path.is_file():
        with Registry(registry_path) as registry:
            registry_status = registry.status()
    calibration, drift = None, None
    artifact = root / "research" / "forward-calibration.json"
    if artifact.is_file() and artifact.stat().st_size <= 256_000:
        try:
            read = json.loads(artifact.read_bytes())
            metrics = read["calibration_metrics"]
            known = datetime.fromisoformat(metrics["as_of"])
            if metrics["mode"] == "forward" and known <= datetime.now(UTC):
                calibration, drift = metrics, read.get("drift")
        except (OSError, TypeError, KeyError, ValueError):
            pass
    reports = []
    for filename in ("offline-fixture.json", "historical-pit.json", "historical-modern-llm.json"):
        artifact = root / "research" / filename
        if not artifact.is_file() or artifact.stat().st_size > 8_000_000:
            continue
        try:
            row = json.loads(artifact.read_bytes())
            if row["mode"] not in ("offline_fixture", "historical_point_in_time", "historical_modern_llm"):
                continue
            reports.append({key: row.get(key) for key in ("mode", "data_version", "as_of")})
        except (OSError, TypeError, KeyError, ValueError):
            continue
    runner = getattr(request.app.state, "runner", None)
    portfolio = runner.portfolio if runner else getattr(request.app.state, "portfolio", None)
    window = runner.state.recent(200) if runner else []
    telemetry = [
        row[key] for row in window for key in ("inference", "verification_inference", "local_inference")
        if isinstance(row.get(key), dict)
    ]
    backends = dict(Counter(row["backend"] for row in telemetry))
    tokens = [row["usage"]["total_tokens"] for row in telemetry
              if row.get("usage") and isinstance(row["usage"].get("total_tokens"), int)]
    durations = sorted(row["elapsed_ms"] for row in telemetry if isinstance(row.get("elapsed_ms"), int))
    move = portfolio.benchmark_move() if portfolio else None
    market = "insufficient_quotes" if move is None else "rising" if move > Decimal(".001") else "falling" if move < -Decimal(".001") else "range_bound"
    return {
        "mode": "forward_paper",
        "market": {"regime": market, "reference": "SPY/QQQ", "window": "5min_indicative", "return": move},
        "registry": registry_status,
        "experiments": reports,
        "calibration": calibration,
        "drift": drift,
        "inference": {"window_events": len(window), "backends": backends,
                      "reported_total_tokens": sum(tokens) if tokens else None,
                      "p95_latency_ms": durations[int(.95 * (len(durations) - 1))] if durations else None,
                      "incremental_alpha": None, "incremental_alpha_status": "awaiting_matched_forward_samples"},
    }
