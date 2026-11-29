from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from statistics import mean, stdev

from portfolio.decision import ONE, ZERO, decimal
from quant.calendar import EASTERN, SessionClock


def fields(value) -> dict:
    if isinstance(value, dict):
        return value
    return asdict(value) if is_dataclass(value) else value.model_dump()


def statistics(marks, fills, initial_equity: Decimal, *, initial_cny: Decimal, costs: dict | None = None) -> dict:
    values = [fields(mark) for mark in marks]
    points = sorted((mark for mark in values if not mark.get("missing_symbols")),
                    key=lambda mark: mark["at"])
    terminal = points[-1] if points else {}
    daily = {}
    curve = []
    daily_usd = {}
    used = []
    drawdown = usd_drawdown = ZERO
    peak, usd_peak = initial_cny, initial_equity
    clock = SessionClock()
    for point in points:
        timestamp = point["at"]
        if isinstance(timestamp, str):
            timestamp = datetime.fromisoformat(timestamp)
        equity = decimal(point["equity_cny"])
        session = timestamp.astimezone(EASTERN).date()
        equity_usd = decimal(point["equity_usd"])
        if clock.calendar.is_session(session.isoformat()):
            daily[session] = equity
            daily_usd[session] = equity_usd
        usd_peak = max(usd_peak, equity_usd)
        usd_drawdown = min(usd_drawdown, equity_usd / usd_peak - 1) if usd_peak > 0 else usd_drawdown
        used.append(decimal(point.get("margin_used_usd")) / equity_usd if equity_usd > 0 else ZERO)
        peak = max(peak, equity)
        low = min(ZERO, equity / peak - 1) if peak else ZERO
        drawdown = min(drawdown, low)
        curve.append({"at": timestamp, "nav_cny": equity, "nav_usd": equity_usd, "drawdown": low})
    returns = []
    start = initial_cny
    for equity in daily.values():
        if start > 0:
            returns.append(equity / start - 1)
        start = equity
    shortfall = sum(min(ZERO, value) ** 2 for value in returns)
    downside = (shortfall / len(returns)).sqrt() if returns and shortfall else ZERO
    returns_mean = mean(returns) if returns else ZERO
    volatility = stdev(returns) if len(returns) > 1 else ZERO
    annualizer = Decimal(252).sqrt()
    all_fills = [fields(fill) for fill in fills]
    closed = [
        decimal(fill.get("realized_pnl_usd"))
        for fill in all_fills
        if decimal(fill.get("closed_quantity", fill.get("realized_pnl_usd"))) != 0
    ]
    wins = [value for value in closed if value > 0]
    losses = [-value for value in closed if value < 0]
    turnover = sum(abs(decimal(fill.get("quantity"))) * decimal(fill.get("price"))
                   * decimal(fill.get("multiplier"), ONE) for fill in all_fills)
    leverages = [
        decimal(point.get("gross_exposure_usd")) / decimal(point["equity_usd"])
        for point in points if decimal(point["equity_usd"]) > 0
    ]
    nav = decimal(terminal.get("equity_cny"), initial_cny)
    prior = points[0]["at"] if points else None
    cost = sum((decimal(value) for value in (costs or {}).values()), ZERO)
    pnl_usd = decimal(terminal.get("equity_usd"), initial_equity) - initial_equity
    measurements = {
        "CNY": annual_metrics(daily, initial_cny),
        "USD": annual_metrics(daily_usd, initial_equity),
    }
    if points:
        for currency, loss in (("CNY", -drawdown), ("USD", -usd_drawdown)):
            result = measurements[currency]
            result["maximum_drawdown"] = loss
            result["calmar"] = result["cagr"] / loss if result["cagr"] is not None and loss else None
    today_values = list(daily.values())
    last_close = today_values[-2] if len(today_values) >= 2 else initial_cny
    stride = max(1, (len(curve) + 479) // 480)
    chart = curve[::stride]
    if curve and chart[-1] != curve[-1]:
        chart.append(curve[-1])
    return {
        "as_of": terminal.get("at"), "first_mark_at": prior, "nav_cny": nav, "nav_usd": decimal(
            terminal.get("equity_usd"), initial_equity
        ), "return_cny": nav / initial_cny - 1 if initial_cny else None,
        "today_return": nav / last_close - 1 if last_close > 0 else None,
        "max_drawdown": -drawdown,
        "sharpe": returns_mean / volatility * annualizer if len(returns) >= 20 and volatility else None,
        "sortino": returns_mean / downside * annualizer if len(returns) >= 20 and downside else None,
        "win_rate": Decimal(len(wins)) / len(closed) if closed else None,
        "profit_factor": sum(wins) / sum(losses) if losses else None,
        "payoff_ratio": mean(wins) / mean(losses) if wins and losses else None,
        "turnover": turnover / initial_equity if initial_equity else None, "fills": len(all_fills),
        "average_leverage": mean(leverages) if leverages else ZERO,
        "peak_leverage": max(leverages, default=ZERO), "costs": costs or {},
        "capital_utilization": mean(used) if used else ZERO,
        "trading_cost_to_positive_pnl": cost / pnl_usd if pnl_usd > 0 else None,
        "currency_metrics": measurements, "daily_cny": {str(key): value for key, value in daily.items()},
        "daily_usd": {str(key): value for key, value in daily_usd.items()},
        "curve": chart,
    }


def annual_metrics(daily: dict, start: Decimal) -> dict:
    values = list(daily.values())
    peak = start
    max_drawdown = ZERO
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            max_drawdown = max(max_drawdown, ONE - value / peak)
    samples = [new / old - 1 for old, new in pairwise(values) if old > 0]
    sigma = stdev(samples) if len(samples) >= 20 else ZERO
    downside = (sum(min(ZERO, r) ** 2 for r in samples) / len(samples)).sqrt() if samples else ZERO
    span = (max(daily) - min(daily)).days if len(daily) > 1 else 0
    cagr = None
    if span >= 365 and values and min(values[0], values[-1]) > 0:
        cagr = (values[-1] / values[0]) ** (Decimal("365.2425") / span) - 1
    tail = sorted(samples)[:max(1, len(samples) // 20)]
    return {
        "cagr": cagr, "annualized_volatility": sigma * Decimal(252).sqrt() if len(samples) >= 20 else None,
        "sharpe": mean(samples) / sigma * Decimal(252).sqrt() if sigma else None,
        "sortino": mean(samples) / downside * Decimal(252).sqrt() if len(samples) >= 20 and downside else None,
        "calmar": cagr / max_drawdown if cagr is not None and max_drawdown else None,
        "maximum_drawdown": max_drawdown if values else None,
        "expected_shortfall_95": -mean(tail) if len(samples) >= 60 else None,
        "daily_returns": len(samples), "annualization_status": "available" if cagr is not None else "insufficient_duration",
    }


def benchmark_metrics(marks: dict[str, Decimal], benchmark: dict[str, Decimal]) -> dict:
    days = sorted(marks.keys() & benchmark.keys())
    pairs = [
        (marks[end] / marks[start] - 1, benchmark[end] / benchmark[start] - 1)
        for start, end in pairwise(days)
        if min(marks[start], benchmark[start]) > 0
    ]
    if len(pairs) < 20:
        return {"beta": None, "alpha_annualized_linear": None, "count": len(pairs), "status": "insufficient_paired_days"}
    model_mean = mean(row[0] for row in pairs)
    market_mean = mean(row[1] for row in pairs)
    variance = sum((market - market_mean) ** 2 for _, market in pairs)
    if not variance:
        return {"beta": None, "alpha_annualized_linear": None, "count": len(pairs), "status": "flat_benchmark"}
    beta = sum((value - model_mean) * (market - market_mean) for value, market in pairs) / variance
    return {"beta": beta, "alpha_annualized_linear": (model_mean - beta * market_mean) * 252,
            "count": len(pairs), "status": "available"}


def walk_forward(rows: list[dict], train_days: int, test_days: int) -> list[dict]:
    """Choose entry confidence using only trades whose outcomes were known before the next window."""
    if min(train_days, test_days) < 1:
        raise ValueError("positive training and test windows required")
    records = []
    for row in rows:
        entry, exit_at = (datetime.fromisoformat(row[key]) for key in ("decided_at", "outcome_at"))
        if entry.tzinfo is None or exit_at.tzinfo is None or exit_at < entry:
            raise ValueError("walk-forward rows require aware, chronological timestamps")
        records.append((entry, exit_at, decimal(row["confidence"]), decimal(row["net_return"])))
    if not records:
        return []
    records.sort()
    cutoff = records[0][0] + timedelta(days=train_days)
    end = max(record[1] for record in records)
    windows = []
    while cutoff < end:
        stop = cutoff + timedelta(days=test_days)
        train_start = cutoff - timedelta(days=train_days)
        train = [row for row in records if train_start <= row[0] < cutoff and row[1] < cutoff]
        test = [row for row in records if cutoff <= row[0] < stop and row[1] < stop]
        thresholds = (Decimal(".55"), Decimal(".65"), Decimal(".75"), Decimal(".85"))
        if train and test:
            def train_score(value, sample=train):
                return sum((row[3] for row in sample if row[2] >= value), ZERO)
            threshold = max(thresholds, key=train_score)
            selected = [row[3] for row in test if row[2] >= threshold]
            windows.append({"start": cutoff, "end": stop, "training_observations": len(train),
                            "testing_observations": len(test), "selected": len(selected),
                            "min_confidence": threshold, "sum_oos_net_return": sum(selected, ZERO)})
        cutoff = stop
    return windows
