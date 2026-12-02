from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from itertools import pairwise
from statistics import mean, stdev

from portfolio.decision import ONE, ZERO, decimal
from quant.calendar import EASTERN, SessionClock, utc

_CLOSE_TOLERANCE = timedelta(minutes=5)
_ANNUALIZER = Decimal(252).sqrt()
_CURVE_LIMIT = 480


def fields(value) -> dict:
    if isinstance(value, dict):
        return value
    return asdict(value) if is_dataclass(value) else value.model_dump()


@dataclass(frozen=True, slots=True)
class PerformancePoint:
    at: datetime
    nav_cny: Decimal
    nav_usd: Decimal
    collateral_usd: Decimal
    gross_usd: Decimal
    margin_usd: Decimal

    @classmethod
    def from_mark(cls, mark) -> PerformancePoint | None:
        point = fields(mark)
        if point.get("missing_symbols"):
            return None
        fx = decimal(point.get("fx_cny_per_usd"))
        cash_cny = decimal(point.get("cash_cny"))
        if cash_cny and fx <= ZERO:
            return None
        collateral = decimal(point["equity_usd"])
        usd_total = collateral + (cash_cny / fx if cash_cny else ZERO)
        return cls(
            utc(point["at"]),
            decimal(point["equity_cny"]),
            usd_total,
            collateral,
            decimal(point.get("gross_exposure_usd")),
            decimal(point.get("margin_used_usd")),
        )

    @classmethod
    def from_row(cls, data: dict) -> PerformancePoint:
        return cls(
            utc(data["at"]),
            Decimal(data["nav_cny"]),
            Decimal(data["nav_usd"]),
            Decimal(data["collateral_usd"]),
            Decimal(data["gross_usd"]),
            Decimal(data["margin_usd"]),
        )


def market_day(at: datetime) -> date:
    return at.astimezone(EASTERN).date()


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, EASTERN).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time.min, EASTERN).astimezone(UTC)
    return start, end


@lru_cache(maxsize=4096)
def _session_close(day: date) -> datetime | None:
    calendar = SessionClock().calendar
    label = day.isoformat()
    if not calendar.is_session(label):
        return None
    return utc(calendar.session_close(label).to_pydatetime())


def _is_close(point: PerformancePoint, day: date) -> bool:
    close = _session_close(day)
    return close is not None and close - _CLOSE_TOLERANCE <= point.at <= close


def _loss(peak: Decimal, value: Decimal) -> Decimal:
    return max(ZERO, ONE - value / peak) if peak > ZERO else ZERO


@dataclass(slots=True)
class PerformanceDay:
    day: date
    first: PerformancePoint
    last: PerformancePoint
    close: PerformancePoint | None
    cny_low: PerformancePoint
    cny_high: PerformancePoint
    usd_low: PerformancePoint
    usd_high: PerformancePoint
    worst_cny: PerformancePoint
    cny_drawdown: Decimal = ZERO
    usd_drawdown: Decimal = ZERO
    points: int = 1
    lever_count: int = 0
    lever_sum: Decimal = ZERO
    lever_max: Decimal = ZERO
    margin_sum: Decimal = ZERO

    @property
    def cny_min(self) -> Decimal:
        return self.cny_low.nav_cny

    @property
    def cny_max(self) -> Decimal:
        return self.cny_high.nav_cny

    @property
    def usd_min(self) -> Decimal:
        return self.usd_low.nav_usd

    @property
    def usd_max(self) -> Decimal:
        return self.usd_high.nav_usd

    @classmethod
    def from_point(cls, point: PerformancePoint) -> PerformanceDay:
        day = market_day(point.at)
        close = point if _is_close(point, day) else None
        row = cls(day, point, point, close, point, point, point, point, point)
        row._add_leverage(point)
        return row

    @classmethod
    def from_row(cls, value: dict) -> PerformanceDay:
        data = {**value, "day": date.fromisoformat(value["day"])}
        for key in ("first", "last", "close", "cny_low", "cny_high", "usd_low", "usd_high", "worst_cny"):
            if data[key] is not None:
                data[key] = PerformancePoint.from_row(data[key])
        for key in ("cny_drawdown", "usd_drawdown", "lever_sum", "lever_max", "margin_sum"):
            data[key] = Decimal(data[key])
        return cls(**data)

    def _add_leverage(self, point: PerformancePoint) -> None:
        if point.collateral_usd > ZERO:
            leverage = point.gross_usd / point.collateral_usd
            self.lever_count += 1
            self.lever_sum += leverage
            self.lever_max = max(self.lever_max, leverage)
            self.margin_sum += point.margin_usd / point.collateral_usd

    def append(self, point: PerformancePoint) -> None:
        if point.at < self.last.at or market_day(point.at) != self.day:
            raise ValueError("Daily performance points must be chronological within one Eastern date")
        self.last = point
        self.points += 1
        if _is_close(point, self.day):
            self.close = point
        if point.nav_cny < self.cny_min:
            self.cny_low = point
        if point.nav_cny > self.cny_max:
            self.cny_high = point
        if point.nav_usd < self.usd_min:
            self.usd_low = point
        if point.nav_usd > self.usd_max:
            self.usd_high = point
        loss = _loss(self.cny_max, point.nav_cny)
        if loss > self.cny_drawdown:
            self.cny_drawdown, self.worst_cny = loss, point
        self.usd_drawdown = max(self.usd_drawdown, _loss(self.usd_max, point.nav_usd))
        self._add_leverage(point)


def _summarize(points: list[PerformancePoint]) -> list[PerformanceDay]:
    result = []
    for point in points:
        if not result or result[-1].day != market_day(point.at):
            result.append(PerformanceDay.from_point(point))
        else:
            result[-1].append(point)
    return result


def _adjacent(daily: dict[date, Decimal]):
    if len(daily) > 1:
        calendar = SessionClock().calendar
        labels = calendar.sessions_in_range(min(daily).isoformat(), max(daily).isoformat())
        yield from pairwise(label.date() for label in labels)


def _normalized_days(daily: dict) -> dict[date, Decimal]:
    return {
        date.fromisoformat(day) if isinstance(day, str) else day: decimal(value)
        for day, value in daily.items()
    }


def annual_metrics(
    daily: dict,
    start: Decimal,
    *,
    opened_at: datetime | None = None,
    terminal: Decimal | None = None,
    terminal_at: datetime | None = None,
    full_drawdown: Decimal | None = None,
    observed_nonpositive: bool = False,
) -> dict:
    closes = _normalized_days(daily)
    ordered = sorted(closes.items())
    peak, drawdown = start, ZERO
    for _, value in ordered:
        peak = max(peak, value)
        drawdown = max(drawdown, _loss(peak, value))
    adjacent = list(_adjacent(closes))
    observed_nonpositive = observed_nonpositive or any(value <= ZERO for value in closes.values())
    samples = [
        closes[end] / closes[previous] - ONE
        for previous, end in adjacent
        if previous in closes and end in closes and closes[previous] > ZERO
    ]
    # Keep observed terminal losses. Gaps and missing starting equity do not become daily returns.
    sigma = stdev(samples) if len(samples) >= 20 else ZERO
    upside_mean = mean(samples) if samples else ZERO
    downside = (sum(min(ZERO, value) ** 2 for value in samples) / len(samples)).sqrt() if samples else ZERO
    cagr = None
    drawdown = full_drawdown if full_drawdown is not None else drawdown
    if opened_at is not None and terminal_at is not None:
        duration = utc(terminal_at) - utc(opened_at)
        span = Decimal(duration // timedelta(microseconds=1)) / Decimal(86_400_000_000)
        before, after = start, terminal
    elif len(ordered) >= 2:
        span = (ordered[-1][0] - ordered[0][0]).days
        before, after = ordered[0][1], ordered[-1][1]
    else:
        span, before, after = 0, None, None
    if observed_nonpositive:
        status = "nonpositive_equity"
    elif span < 365 or before is None or after is None:
        status = "insufficient_duration"
    elif min(before, after) <= ZERO:
        status = "nonpositive_equity"
    else:
        cagr = (after / before) ** (Decimal("365.2425") / span) - ONE
        status = "available"
    tail = sorted(samples)[: max(1, len(samples) // 20)]
    return {
        "cagr": cagr,
        "annualized_volatility": sigma * _ANNUALIZER if len(samples) >= 20 and not observed_nonpositive else None,
        "sharpe": upside_mean / sigma * _ANNUALIZER if sigma and not observed_nonpositive else None,
        "sortino": upside_mean / downside * _ANNUALIZER
        if len(samples) >= 20 and downside and not observed_nonpositive else None,
        "calmar": cagr / drawdown if cagr is not None and drawdown else None,
        "maximum_drawdown": drawdown if ordered or full_drawdown is not None else None,
        "expected_shortfall_95": -mean(tail) if len(samples) >= 60 and not observed_nonpositive else None,
        "daily_returns": len(samples),
        "possible_daily_returns": len(adjacent),
        "missing_day_pairs": sum(previous not in closes or end not in closes for previous, end in adjacent),
        "annualization_status": status, "risk_free_rate": ZERO, "annualization_sessions": 252,
    }


def _previous_close(at: datetime, closes: dict[date, Decimal]) -> Decimal | None:
    day = market_day(at)
    calendar = SessionClock().calendar
    label = day.isoformat()
    session = (
        calendar.previous_session(label)
        if calendar.is_session(label)
        else calendar.date_to_session(label, direction="previous")
    )
    return closes.get(session.date())


def _curve_points(points: list[dict]) -> list[dict]:
    if len(points) <= _CURVE_LIMIT:
        return points
    last = len(points) - 1
    chosen = {n * last // (_CURVE_LIMIT - 2) for n in range(_CURVE_LIMIT - 1)}
    worst = min(range(len(points)), key=lambda index: points[index]["drawdown"])
    return [points[index] for index in sorted(chosen | {worst})]


def statistics(
    marks,
    fills,
    initial_equity: Decimal,
    *,
    initial_cny: Decimal,
    costs: dict | None = None,
    days: list[PerformanceDay] | None = None,
    opened_at: datetime | None = None,
) -> dict:
    points = sorted(
        (point for mark in marks if (point := PerformancePoint.from_mark(mark)) is not None),
        key=lambda point: point.at,
    )
    summaries = _summarize(points) if days is None else sorted(days, key=lambda day: day.day)
    closes_cny = {day.day: day.close.nav_cny for day in summaries if day.close is not None}
    closes_usd = {day.day: day.close.nav_usd for day in summaries if day.close is not None}
    terminal = summaries[-1].last if summaries else None
    nav_cny = terminal.nav_cny if terminal else initial_cny
    nav_usd = terminal.nav_usd if terminal else initial_equity
    peak_cny, peak_usd = initial_cny, initial_equity
    drawdown_cny = drawdown_usd = ZERO
    recent = {}
    for point in points:
        recent.setdefault(market_day(point.at), []).append(point)
    curve = []
    for day in summaries:
        drawdown_cny = max(drawdown_cny, _loss(peak_cny, day.cny_min), day.cny_drawdown)
        drawdown_usd = max(drawdown_usd, _loss(peak_usd, day.usd_min), day.usd_drawdown)
        sample = {
            day.first.at: day.first,
            day.last.at: day.last,
            day.cny_high.at: day.cny_high,
            day.cny_low.at: day.cny_low,
            day.worst_cny.at: day.worst_cny,
        }
        sample.update({point.at: point for point in recent.get(day.day, ())})
        trace_peak = peak_cny
        for point in sorted(sample.values(), key=lambda point: point.at):
            trace_peak = max(trace_peak, point.nav_cny)
            loss = max(_loss(trace_peak, point.nav_cny), day.cny_drawdown if point == day.worst_cny else ZERO)
            curve.append(
                {"at": point.at, "nav_cny": point.nav_cny, "nav_usd": point.nav_usd, "drawdown": -loss}
            )
        peak_cny, peak_usd = max(peak_cny, day.cny_max), max(peak_usd, day.usd_max)

    all_fills = [fields(fill) for fill in fills]
    closed = [
        decimal(fill.get("realized_pnl_usd"))
        for fill in all_fills
        if decimal(fill.get("closed_quantity", fill.get("realized_pnl_usd"))) != ZERO
    ]
    wins, losses = [value for value in closed if value > ZERO], [-value for value in closed if value < ZERO]
    turnover = sum(
        abs(decimal(fill.get("quantity"))) * decimal(fill.get("price")) * decimal(fill.get("multiplier"), ONE)
        for fill in all_fills
    )
    terminal_at = terminal.at if terminal else None
    measurements = {
        "CNY": annual_metrics(
            closes_cny,
            initial_cny,
            opened_at=opened_at,
            terminal=nav_cny,
            terminal_at=terminal_at,
            full_drawdown=drawdown_cny if terminal else None,
            observed_nonpositive=any(day.cny_min <= ZERO for day in summaries),
        ),
        "USD": annual_metrics(
            closes_usd,
            initial_equity,
            opened_at=opened_at,
            terminal=nav_usd,
            terminal_at=terminal_at,
            full_drawdown=drawdown_usd if terminal else None,
            observed_nonpositive=any(day.usd_min <= ZERO for day in summaries),
        ),
    }
    previous_cny = _previous_close(terminal.at, closes_cny) if terminal else None
    previous_usd = _previous_close(terminal.at, closes_usd) if terminal else None
    cost = sum((decimal(value) for value in (costs or {}).values()), ZERO)
    pnl_usd = nav_usd - initial_equity
    lever_count = sum(day.lever_count for day in summaries)
    return {
        "as_of": terminal_at,
        "first_mark_at": summaries[0].first.at if summaries else None,
        "nav_cny": nav_cny,
        "nav_usd": nav_usd,
        "return_cny": nav_cny / initial_cny - ONE if initial_cny else None,
        "return_usd": nav_usd / initial_equity - ONE if initial_equity else None,
        "today_return": nav_cny / previous_cny - ONE
        if previous_cny is not None and previous_cny > ZERO
        else None,
        "today_return_usd": nav_usd / previous_usd - ONE
        if previous_usd is not None and previous_usd > ZERO
        else None,
        "max_drawdown": drawdown_cny,
        "max_drawdown_usd": drawdown_usd,
        "sharpe": measurements["CNY"]["sharpe"],
        "sortino": measurements["CNY"]["sortino"],
        "win_rate": Decimal(len(wins)) / len(closed) if closed else None,
        "profit_factor": sum(wins) / sum(losses) if losses else None,
        "payoff_ratio": mean(wins) / mean(losses) if wins and losses else None,
        "turnover": turnover / initial_equity if initial_equity else None,
        "fills": len(all_fills),
        "average_leverage": sum((day.lever_sum for day in summaries), ZERO) / lever_count
        if lever_count
        else ZERO,
        "peak_leverage": max((day.lever_max for day in summaries), default=ZERO),
        "costs": costs or {},
        "capital_utilization": sum((day.margin_sum for day in summaries), ZERO) / lever_count
        if lever_count
        else ZERO,
        "trading_cost_to_positive_pnl": cost / pnl_usd if pnl_usd > ZERO else None,
        "currency_metrics": measurements,
        "daily_cny": {str(key): value for key, value in closes_cny.items()},
        "daily_usd": {str(key): value for key, value in closes_usd.items()},
        "curve": _curve_points(curve),
    }


def benchmark_metrics(marks: dict[str, Decimal], benchmark: dict[str, Decimal]) -> dict:
    account, market = _normalized_days(marks), _normalized_days(benchmark)
    paired = {day: account[day] for day in account.keys() & market.keys()}
    pairs = [
        (account[end] / account[start] - ONE, market[end] / market[start] - ONE)
        for start, end in _adjacent(paired)
        if start in paired and end in paired and min(account[start], market[start]) > ZERO
    ]
    if len(pairs) < 20:
        return {
            "beta": None,
            "alpha_annualized_linear": None,
            "count": len(pairs),
            "status": "insufficient_paired_days",
        }
    model_mean = mean(row[0] for row in pairs)
    market_mean = mean(row[1] for row in pairs)
    variance = sum((market_return - market_mean) ** 2 for _, market_return in pairs)
    if not variance:
        return {
            "beta": None,
            "alpha_annualized_linear": None,
            "count": len(pairs),
            "status": "flat_benchmark",
        }
    beta = (
        sum((value - model_mean) * (market_return - market_mean) for value, market_return in pairs) / variance
    )
    return {
        "beta": beta,
        "alpha_annualized_linear": (model_mean - beta * market_mean) * 252,
        "count": len(pairs),
        "status": "available",
    }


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
            windows.append(
                {
                    "start": cutoff,
                    "end": stop,
                    "training_observations": len(train),
                    "testing_observations": len(test),
                    "selected": len(selected),
                    "min_confidence": threshold,
                    "sum_oos_net_return": sum(selected, ZERO),
                }
            )
        cutoff = stop
    return windows
