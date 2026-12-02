from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

import polars as pl

from .calendar import EASTERN, HORIZONS
from .market import BAR_SIZE, Bar


def _move(end: float, start: float | None) -> float | None:
    return None if start is None else 100 * (end / start - 1)


def snapshot(bars: Sequence[Bar], previous_close: datetime, as_of: datetime) -> dict:
    if not bars:
        return {"status": "unavailable"}

    frame = pl.DataFrame(bars).filter(pl.col("timestamp") <= as_of)
    if "available_at" in frame.columns:
        frame = frame.filter(pl.col("available_at") <= as_of)
    frame = frame.sort("timestamp")
    if frame.is_empty():
        return {"status": "unavailable"}
    latest = frame.row(-1, named=True)
    end, close = latest["timestamp"], latest["close"]
    origin = end - timedelta(minutes=15)
    closes = frame.filter(pl.col("timestamp").is_in([origin, previous_close]))
    baselines = dict(closes.select("timestamp", "close").iter_rows())
    current_volume = frame.filter(pl.col("timestamp") > origin)
    relative_volume = _relative_volume(frame, current_volume, end)
    return {
        "status": "stale" if as_of - end > timedelta(minutes=20) else "available",
        "timestamp": end.isoformat(),
        **{key: latest[key].isoformat() for key in ("received_at", "available_at") if latest.get(key) is not None},
        "open": latest["open"],
        "high": latest["high"],
        "low": latest["low"],
        "close": close,
        "volume": latest["volume"],
        "move_15m_pct": _move(close, baselines.get(origin)),
        "move_day_pct": _move(close, baselines.get(previous_close)),
        "volume_15m_ratio": relative_volume,
    }


def _relative_volume(frame: pl.DataFrame, current: pl.DataFrame, end: datetime) -> float | None:
    if current.height != 3 or current["timestamp"][0] != end - 2 * BAR_SIZE:
        return None
    local_end = end.astimezone(EASTERN)
    slots = [(local_end - i * BAR_SIZE).strftime("%H:%M") for i in range(3)]
    # Compare the same Eastern time slots across prior dates, not busy opens against midday.
    peers = (
        frame.with_columns(pl.col("timestamp").dt.convert_time_zone(str(EASTERN)).alias("local"))
        .filter(
            (pl.col("local").dt.date() < local_end.date()) & pl.col("local").dt.strftime("%H:%M").is_in(slots)
        )
        .group_by(pl.col("local").dt.date())
        .agg(pl.len().alias("n"), pl.col("volume").sum())
        .filter(pl.col("n") == 3)
    )
    if peers.height < 3:
        return None
    typical = peers["volume"].median()
    return float(current["volume"].sum() / typical) if typical and typical > 0 else None


def chase_flags(snapshot: dict, direction: str, move_15m: float, move_day: float, volume: float) -> list[str]:
    if snapshot["status"] != "available":
        return ["MARKET_DATA_UNAVAILABLE"]
    signed = -1 if direction == "short" else 1
    short_move = snapshot["move_15m_pct"]
    day_move = snapshot["move_day_pct"]
    volume_ratio = snapshot["volume_15m_ratio"]
    short_risk = short_move is not None and signed * short_move >= move_15m
    day_risk = day_move is not None and signed * day_move >= move_day
    volume_risk = (
        volume_ratio is not None
        and volume_ratio >= volume
        and short_move is not None
        and signed * short_move >= move_15m / 2
    )
    flags = ["CHASE_RISK"] if short_risk or day_risk or volume_risk else []
    if short_move is None or day_move is None:
        flags.append("MARKET_DATA_INCOMPLETE")
    return flags


def _wilson(wins: int, count: int) -> tuple[float, float] | None:
    if not count:
        return None
    z = 1.959963984540054
    p = wins / count
    denominator = 1 + z * z / count
    center = (p + z * z / (2 * count)) / denominator
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * count)) / count) / denominator
    return max(0.0, center - spread), min(1.0, center + spread)


def car_summary(studies: Iterable[dict], direction: str) -> dict:
    studies = list(studies)
    signed = -1 if direction == "short" else 1
    summary = {}
    for horizon in HORIZONS:
        values = [float(row[f"car_{horizon}"]) for row in studies if row.get(f"car_{horizon}") is not None]
        wins = sum(signed * value > 0 for value in values)
        summary[horizon] = {
            "n": len(values),
            "average_car": statistics.mean(values) if values else None,
            "directional_win_rate": wins / len(values) if values else None,
            "win_rate_ci95": _wilson(wins, len(values)),
        }
    return summary


def accumulated_abnormal_return(pairs: Sequence[tuple[float, float]]) -> float:
    path = pl.DataFrame(pairs, schema=["target", "benchmark"], orient="row")
    return float(path.select((pl.col("target").pct_change() - pl.col("benchmark").pct_change()).sum()).item())


def performance(rows: Iterable[dict]) -> dict:
    ordered = sorted(rows, key=lambda row: (row["observed_at"], row["signal_id"]))
    returns = [row["gross_return"] for row in ordered]
    gains, losses = [value for value in returns if value > 0], [-value for value in returns if value < 0]
    return {
        "n": len(returns),
        "win_rate": len(gains) / len(returns) if returns else None,
        "win_rate_ci95": _wilson(len(gains), len(returns)),
        "payoff_ratio": statistics.mean(gains) / statistics.mean(losses) if gains and losses else None,
        "profit_factor": sum(gains) / sum(losses) if losses else None,
        "mean_signal_return": statistics.mean(returns) if returns else None,
        "max_drawdown": None,
        "scope": "independent_fixed_horizon_signals",
    }
