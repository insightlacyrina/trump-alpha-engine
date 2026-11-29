from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

from portfolio.archive import ExecutionArchive
from portfolio.decision import (
    ONE,
    QUANTITY_STEP,
    ZERO,
    Decision,
    EventEvidence,
    Idea,
    classify,
    decide,
    decimal,
    decision_id,
    event_block,
    evidence_from,
    ideas_for,
    signal_confidence,
)
from portfolio.engine import RiskLimits
from portfolio.performance import benchmark_metrics, fields, statistics
from portfolio.sizing import allocate, approved_probability, proposal_expectancy
from portfolio.supervision import backup_databases, periodic
from portfolio.types import ACTIVE_STATUSES, OrderRequest
from quant.calendar import EASTERN, SessionClock
from research.registry import Registry

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Scenario:
    code: str
    label: str
    mode: str
    cost_bps: Decimal = ZERO
    reference_symbol: str = ""


def scenarios(settings) -> tuple[Scenario, ...]:
    slippage = settings.portfolio_slippage_bps
    return (
        Scenario("A", "Hybrid Alpha · 4x/2x", "leveraged", slippage),
        Scenario("M2", "Hybrid Alpha · 2x", "margin_2x", slippage),
        Scenario("DA", "Adaptive Alpha · 4x/2x", "adaptive", slippage),
        Scenario("L", "Local Alpha", "local", slippage),
        Scenario("CS", "Core–Satellite Alpha", "core_satellite", slippage, "SPY"),
        Scenario("B", "Trump Alpha 1x", "unleveraged", slippage),
        Scenario("C", "规则事件", "rules", slippage),
        Scenario("D", "SPY 买入持有", "hold", slippage, "SPY"),
        Scenario("E", "QQQ 买入持有", "hold", slippage, "QQQ"),
        Scenario("MKT2", "SPY 2x 杠杆基准", "levered_hold", slippage, "SPY"),
        Scenario("F", "美元现金", "cash"),
        Scenario("I", "杠杆 · 理想成交", "ideal"),
        Scenario("S0", "杠杆 · 0 bp 滑点", "sensitivity", ZERO),
        Scenario("S10", "杠杆 · 10 bp 滑点", "sensitivity", Decimal(10)),
        *((Scenario("X", "线性合成远期", "synthetic_forward", slippage),)
          if settings.portfolio_synthetic_enabled else ()),
        *((Scenario("P", "Alpaca Paper", "paper"),) if settings.portfolio_paper_enabled
          and settings.portfolio_paper_key.get_secret_value()
          and settings.portfolio_paper_secret.get_secret_value() else ()),
    )


def scenario_risk(scenario: Scenario, risk: RiskLimits) -> RiskLimits:
    if scenario.mode in {"hold", "cash", "levered_hold"}:
        cap = min(risk.intraday_leverage, risk.overnight_leverage, Decimal(2)) if scenario.mode == "levered_hold" else ONE
        return replace(risk, intraday_leverage=cap, overnight_leverage=cap, max_symbol=cap, max_sector=cap,
                       max_drawdown=None, min_cash_fraction=ZERO, trailing_stop_fraction=None,
                       benchmark_circuit_fraction=None)
    if scenario.mode in {"unleveraged", "rules", "local", "core_satellite"}:
        return replace(risk, intraday_leverage=ONE, overnight_leverage=ONE)
    if scenario.mode == "margin_2x":
        return replace(risk, intraday_leverage=min(risk.intraday_leverage, Decimal(2)))
    return risk


class PortfolioService:
    def __init__(self, settings, ledger, journal, quotes, fx_provider, books: dict[str, object],
                 *, version: str | None = None, pit=None) -> None:
        self.settings = settings
        self.pit = pit
        self.archive = ExecutionArchive(pit, ledger, journal) if pit is not None else None
        self._last_quotes = {}
        self.ledger = ledger
        self.journal = journal
        self.quotes = quotes
        self.fx_provider = fx_provider
        self.engines = books
        self.scenarios = scenarios(settings)
        self.version = version or settings.portfolio_strategy_version
        self.clock = SessionClock()
        self.fx = None
        self.health: dict[str, str] = {}
        self.trade_status: dict = {}
        self.tasks: list[asyncio.Task] = []
        self.quote_max_age = timedelta(seconds=settings.portfolio_max_quote_age_seconds)
        self.event_max_age = timedelta(seconds=settings.portfolio_max_event_age_seconds)
        self._indexes = {symbol: deque(maxlen=300) for symbol in ("SPY", "QQQ")}
        self._dashboard_cache: tuple[datetime, dict] | None = None
        self._registry = settings.data_dir / "research_registry.sqlite3"
        self._approval = None

    def account_id(self, scenario: Scenario) -> str:
        return f"{scenario.code}:{self.version}"

    def start(self, bus, paths: tuple[Path, ...], *, stream: bool, actions=None) -> None:
        self.tasks = [
            asyncio.create_task(periodic(self.refresh_fx, 30, self.health, "fx"), name="portfolio:fx"),
            asyncio.create_task(periodic(self.step, 1, self.health, "execution"), name="portfolio:execution"),
            asyncio.create_task(periodic(lambda: self.consume(bus), 1, self.health, "consumer"), name="portfolio:bus"),
            asyncio.create_task(periodic(
                lambda: asyncio.to_thread(backup_databases, self.settings.data_dir, paths, datetime.now(UTC)),
                21_600, self.health, "backup",
            ), name="portfolio:backup"),
        ]
        if actions is not None:
            self.tasks.append(asyncio.create_task(periodic(
                lambda: actions.refresh(self.ledger, datetime.now(UTC)), 900, self.health, "corporate_actions",
            ), name="portfolio:corporate_actions"))
        if stream:
            self.tasks.append(asyncio.create_task(periodic(self.quotes.run, 2, self.health, "stream")))

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def consume(self, bus) -> None:
        async for message in bus.messages():
            if message.topic == "trade.proposals":
                self.journal.accept(message.key or message.identity, message.payload, datetime.now(UTC))
            await bus.acknowledge(message)

    async def refresh_fx(self) -> None:
        now = datetime.now(UTC)
        self.fx = await self.fx_provider.get(now)
        if self.fx is None:
            raise RuntimeError("fx_reference_unavailable")

    def activate(self, now: datetime) -> None:
        if self.fx is None:
            return
        present = {account.account_id for account in self.ledger.accounts()}
        for scenario in self.scenarios:
            if self.account_id(scenario) in present:
                continue
            self.ledger.open_account(
                self.account_id(scenario), self.fx.rate, now, kind=scenario.mode,
                source_url=self.fx.source_url, fx_observed_at=self.fx.timestamp,
            )

    def eligible(self, now: datetime):
        records = []
        for row in self.journal.pending():
            try:
                payload = json.loads(row["body"])
                event = evidence_from(payload, row["event_id"]) if isinstance(payload, dict) else None
            except (ValueError, TypeError):
                event = None
            if event is None:
                self.journal.finish(row["event_id"], "no_verified_execution_evidence")
                continue
            reason = event_block(payload, event, now, self.event_max_age)
            if reason:
                self.journal.finish(row["event_id"], reason)
            else:
                records.append((payload, event))
        return records

    async def step(self, now: datetime | None = None) -> None:
        current = now if now is not None else datetime.now(UTC)
        if self.archive is not None:
            self.archive.capture(current)
        await self.execute_tick(current)
        if self.archive is not None:
            self.archive.capture(now if now is not None else datetime.now(UTC))

    async def execute_tick(self, now: datetime) -> None:
        self.activate(now)
        self.journal.expire(now, self.event_max_age)
        records = self.eligible(now)
        subscribed = []
        for account in self.ledger.accounts():
            subscribed.extend(position.symbol for position in self.ledger.positions(account.account_id))
            subscribed.extend(order.symbol for order in self.ledger.orders(account.account_id, ACTIVE_STATUSES))
        subscribed += ["SPY", "QQQ"]
        for payload, evidence in records:
            subscribed.extend(row.ticker for row in evidence.exposures)
        pool = await self.quotes.set_symbols(subscribed)
        if self.pit is not None:
            candidates = [self.quotes.fillable(symbol, now, self.quote_max_age) for symbol in pool]
            changed = [q for q in candidates if q is not None
                       and self._last_quotes.get(q.ticker) != (q.timestamp, q.timestamp_ns)]
            if changed:
                await asyncio.to_thread(self.pit.put_quotes, changed)
                self._last_quotes.update({q.ticker: (q.timestamp, q.timestamp_ns) for q in changed})
        self.sample_indexes(now)
        fx = self.fx
        await self.manage_controls(now, fx)
        if fx is None:
            return
        self.record_financing(now)
        if self.journal.get("paused", False):
            return
        for scenario in self.scenarios:
            if scenario.reference_symbol:
                await self.buy_benchmark(scenario, now)
        if records:
            self._approval = self.champion()
        for payload, evidence in records:
            complete = True
            for scenario in self.scenarios:
                if scenario.mode not in {"cash", "hold", "levered_hold"}:
                    complete = await self.consider(scenario, payload, evidence, now) and complete
            if complete:
                self.journal.finish(evidence.event_id, "evaluated")

    async def manage_controls(self, now: datetime, fx) -> None:
        pause = bool(self.journal.get("paused", False))
        requested_flatten = bool(self.journal.get("flatten", False))
        requested_cancel = bool(self.journal.get("cancel", False))
        for code, engine in self.engines.items():
            engine.set_paused(pause)
            try:
                if requested_cancel:
                    await engine.cancel_all(now)
                if requested_flatten and not engine.flatten_pending:
                    await engine.flatten(now)
                self.trade_status[code] = await engine.tick(now, fx)
            except Exception as exc:  # noqa: BLE001
                if self.health.get(code) != type(exc).__name__:
                    LOGGER.warning("Portfolio account %s deferred (%s)", code, type(exc).__name__)
                self.health[code] = type(exc).__name__
            else:
                self.health.pop(code, None)
        if requested_cancel and not any(self.ledger.orders(a.account_id, ACTIVE_STATUSES) for a in self.ledger.accounts()):
            self.journal.set(cancel=False)
        if requested_flatten and not any(
            self.ledger.positions(a.account_id) or self.ledger.orders(a.account_id, ACTIVE_STATUSES)
            for a in self.ledger.accounts()
        ):
            self.journal.set(flatten=False)

    def control(self, action: str) -> dict:
        if action == "resume":
            if self.journal.get("flatten", False):
                raise ValueError("flatten_pending")
            self.journal.set(paused=False)
        elif action == "pause":
            self.journal.set(paused=True)
        elif action == "cancel":
            self.journal.set(cancel=True, paused=True)
        elif action == "flatten":
            self.journal.set(flatten=True, paused=True)
        else:
            raise ValueError("unknown_action")
        pause = bool(self.journal.get("paused", False))
        for engine in self.engines.values():
            engine.set_paused(pause)
        self._dashboard_cache = None
        return self.controls()

    def controls(self) -> dict:
        return {key: bool(self.journal.get(key, False)) for key in ("paused", "cancel", "flatten")}

    def sample_indexes(self, now: datetime) -> None:
        for symbol, series in self._indexes.items():
            quote = self.quotes.fillable(symbol, now, self.quote_max_age)
            if quote and (not series or quote.timestamp > series[-1][0]):
                series.append((quote.timestamp, (decimal(quote.bid) + decimal(quote.ask)) / 2))
            while series and series[0][0] < now - timedelta(minutes=5):
                series.popleft()

    def benchmark_move(self) -> Decimal | None:
        values = [
            series[-1][1] / series[0][1] - 1
            for series in self._indexes.values()
            if len(series) > 1 and series[-1][0] - series[0][0] >= timedelta(seconds=30)
        ]
        return sum(values, ZERO) / len(values) if values else None

    def treatment(self, scenario: Scenario, now: datetime) -> tuple[Decimal, bool]:
        conservative = self.settings.portfolio_mode == "conservative" or scenario.mode == "rules"
        leverage = ONE
        if scenario.mode in {
            "leveraged", "ideal", "sensitivity", "paper", "synthetic_forward", "adaptive", "margin_2x", "levered_hold",
        } and self.settings.portfolio_leverage_enabled:
            # Longer-horizon ideas start under overnight limits. One-hour ideas may use the intraday limit.
            leverage = self.settings.portfolio_overnight_leverage
            if self.session(now) == "regular":
                leverage = self.settings.portfolio_intraday_leverage
        if scenario.mode in {"margin_2x", "levered_hold"}:
            leverage = min(leverage, Decimal(2))
        return leverage, conservative

    def session(self, now: datetime) -> str:
        eastern = now.astimezone(EASTERN)
        label = eastern.date().isoformat()
        if not self.clock.calendar.is_session(label):
            return "closed"
        opening, close = self.clock._bounds(label)
        if opening <= now < close:
            return "regular"
        if datetime.combine(eastern.date(), time(4), EASTERN) <= now < close + timedelta(hours=4):
            return "extended"
        return "closed"

    def equity(self, account_id: str, now: datetime) -> Decimal | None:
        account = self.ledger.account(account_id)
        equity = account.cash_usd
        for position in self.ledger.positions(account_id):
            quote = self.quotes.fillable(position.symbol, now, self.quote_max_age)
            if quote is None:
                return None
            mark = (decimal(quote.bid) + decimal(quote.ask)) / 2
            if position.instrument_type == "synthetic_forward":
                mark -= position.average_cost
            equity += position.quantity * mark * position.multiplier
        return equity

    def champion(self):
        if self._registry.is_file():
            with Registry(self._registry) as registry:
                return registry.champion()
        return None

    async def consider(self, scenario: Scenario, payload: dict, evidence: EventEvidence, now: datetime) -> bool:
        leverage, conservative = self.treatment(scenario, now)
        if scenario.mode == "local":
            if payload.get("backend") != "local_llm" and not payload.get("local_strategy"):
                return True
            if payload.get("local_strategy"):
                payload = {**payload, "strategy": payload["local_strategy"]}
        account = self.account_id(scenario)
        if scenario.code in self.health or self.journal.get("paused", False):
            return False
        if self.session(now) == "closed":
            return False
        reversal = classify(str(payload.get("title") or ""), evidence) == "reversal" and evidence.substantive
        positions = {p.symbol: p for p in self.ledger.positions(account)}
        short_available = self.settings.portfolio_allow_shorts
        ideas = ideas_for(payload, evidence, rules_only=scenario.mode == "rules", allow_shorts=short_available)
        if reversal:
            symbols = {row.ticker for row in evidence.exposures}
            ideas = [Idea(p.symbol, p.quantity > 0, p.sector or "unclassified", ONE)
                     for p in positions.values() if p.symbol in symbols]
        if not ideas:
            return True
        equity = self.equity(account, now)
        if equity is None:
            return False
        result = True
        for idea in ideas:
            identity = decision_id(account, evidence.event_id, idea.symbol)
            existing = self.journal.decision(identity)
            if existing is not None and existing["status"] != "prepared":
                continue
            quote = self.quotes.fillable(idea.symbol, now, self.quote_max_age)
            if quote is None:
                result = False
                continue
            if idea.symbol in positions and not reversal and existing is None:
                continue
            if existing:
                decision = Decision.model_validate_json(existing["body"])
            else:
                limit = leverage if idea.horizon == "1h" else min(leverage, self.settings.portfolio_overnight_leverage)
                allocation_reason = None
                strategy_version = self.version
                min_confidence = Decimal(".65") if conservative else Decimal(".61")
                if scenario.mode == "adaptive" and not reversal:
                    bid, ask = decimal(quote.bid), decimal(quote.ask)
                    spread = (ask - bid) / ((ask + bid) / 2)
                    mark = self.ledger.net_worth_history(account, limit=1)
                    drawdown = abs(mark[-1].drawdown) if mark else ZERO
                    expected, sample_count, volatility = proposal_expectancy(payload, idea.symbol, idea.horizon,
                                                                             idea.short, spread)
                    score = signal_confidence(payload, evidence, idea, self.benchmark_move())
                    model_version = (payload.get("inference") or {}).get("model_version")
                    calibrated = approved_probability(
                        self.settings.data_dir, self._approval.calibration_sha256 if self._approval else None,
                        model_version, score, now,
                    )
                    allocation = allocate(
                        cap=limit, expected_net=expected, independent_samples=sample_count,
                        calibrated_confidence=calibrated, return_volatility=volatility,
                        spread=spread, drawdown=drawdown, vix=decimal(payload.get("vix")) or None,
                        policy_uncertainty=Decimal(".30") if evidence.substantive else Decimal(".65"),
                        horizon=idea.horizon, risk_correlation=Decimal(".35"),
                    )
                    limit, allocation_reason = allocation.leverage, allocation.reason
                    if self._approval is not None:
                        limit *= self._approval.challenger_scale
                        min_confidence = max(min_confidence, self._approval.min_confidence)
                        strategy_version += "+" + self._approval.version
                decision = decide(
                    account_id=account, version=strategy_version, payload=payload, evidence=evidence, idea=idea,
                    observed=now, quote=quote, equity=equity, leverage=limit, size=self.settings.portfolio_base_size,
                    min_confidence=min_confidence,
                    benchmark_move=self.benchmark_move(), conservative=conservative, rules_only=scenario.mode == "rules",
                    flatten=reversal, block_chase_risk=self.settings.portfolio_block_chase_risk,
                )
                if allocation_reason:
                    decision.decision_reason += " / " + allocation_reason
                if reversal:
                    decision.position_size = abs(positions[idea.symbol].quantity)
                self.journal.prepare(decision)
            direction = positions[idea.symbol].quantity > 0 if reversal and idea.symbol in positions else idea.short
            result = await self.submit(scenario, decision, quote, direction, now) and result
        return result

    async def submit(self, scenario: Scenario, decision: Decision, quote, sell: bool, now: datetime) -> bool:
        if decision.action == "skip":
            self.journal.result(decision.id, "skipped", decision.decision_reason)
            return True
        if self.journal.get("paused", False) or self.fx is None:
            return False
        extended = self.session(now) == "extended"
        price = decimal(quote.bid if sell else quote.ask)
        tick = Decimal(".01") if price >= 1 else Decimal(".0001")
        limit_price = (price * (Decimal(".997") if sell else Decimal("1.003"))).quantize(tick)
        hold_until = self.clock.due_times(now).get(decision.expected_horizon)
        quantity = -decision.position_size if sell else decision.position_size
        if scenario.mode != "synthetic_forward" and decision.action != "exit" and (
            sell or not self.settings.portfolio_allow_fractional
        ):
            quantity = quantity.to_integral_value(rounding=ROUND_DOWN)
        if quantity == 0:
            self.journal.result(decision.id, "skipped", "quantity_below_minimum")
            return True
        request = OrderRequest(
            order_id=decision.id, account_id=decision.account_id, symbol=decision.symbol, quantity=quantity,
            order_type="limit" if extended else "market", submitted_at=now, price_hint=price,
            limit_price=limit_price if extended else None, extended_hours=extended, time_in_force="day",
            reason=decision.decision_reason, sector=decision.sector, leverage=max(ONE, decision.leverage),
            instrument_type="synthetic_forward" if scenario.mode == "synthetic_forward" else (
                "etf" if scenario.reference_symbol else "equity"
            ),
            event_id=decision.event_id, strategy_version=decision.strategy_version,
            expires_at=now + timedelta(minutes=2), reduce_only=decision.action == "exit",
            stop_loss_pct=decision.stop_loss_pct if decision.action != "exit" and decision.stop_loss_pct else None, hold_until=hold_until,
        )
        try:
            order = await self.engines[scenario.code].submit(request, now, self.fx)
        except (ValueError, RuntimeError) as exc:
            detail = str(exc)
            self.journal.result(decision.id, "prepared", detail[:150] if not any(
                marker in detail for marker in ("://", "Authorization", "api_key")
            ) else type(exc).__name__)
            return False
        self.journal.result(decision.id, order.status, order.status_reason or "")
        return True

    async def buy_benchmark(self, scenario: Scenario, now: datetime) -> None:
        account_id = self.account_id(scenario)
        symbol = scenario.reference_symbol
        previous_orders = [order for order in self.ledger.orders(account_id)
                           if order.event_id and order.event_id.startswith("benchmark:")]
        if self.session(now) != "regular" or scenario.code in self.health or any(
            order.status in ACTIVE_STATUSES or order.filled_quantity != ZERO for order in previous_orders
        ):
            return
        quote = self.quotes.fillable(symbol, now, self.quote_max_age)
        if quote is None:
            return
        account = self.ledger.account(account_id)
        stamp = account.opened_at
        benchmark_id = "benchmark:" + now.astimezone(EASTERN).date().isoformat()
        if any(order.event_id == benchmark_id for order in previous_orders):
            return
        leverage, _ = self.treatment(scenario, now)
        size = Decimal(".45") if scenario.mode == "core_satellite" else Decimal(".995")
        decision = Decision(
            id=decision_id(account_id, benchmark_id, symbol), account_id=account_id, event_id=benchmark_id,
            event_type="benchmark", source_urls=[], published_at=stamp, first_seen_at=stamp, parsed_at=stamp,
            inferred_at=stamp, decided_at=now, symbol=symbol, action="open_long", leverage=leverage, confidence=ONE,
            catalyst_strength=ZERO, expected_horizon="hold", expected_return=None, invalidation_conditions=[],
            entry_conditions=["First fresh regular-session quote"], exit_conditions=[],
            position_size=(account.initial_usd * size * leverage / decimal(quote.ask)).quantize(
                QUANTITY_STEP, rounding=ROUND_DOWN
            ), decision_reason=f"Buy and hold {symbol}", strategy_version=self.version, sector="benchmark",
            stop_loss_pct=ZERO, price_hint=decimal(quote.ask),
        )
        self.journal.prepare(decision)
        await self.submit(scenario, decision, quote, False, now)

    def record_financing(self, now: datetime) -> None:
        today = now.astimezone(EASTERN).date()
        if self.journal.get("financed_day") == today.isoformat():
            return
        first = max((today - timedelta(days=370)), min(
            (a.opened_at.astimezone(EASTERN).date() for a in self.ledger.accounts()), default=today,
        ))
        last = self.journal.get("financed_day")
        if last is not None:
            first = max(first, datetime.fromisoformat(last).date())
        for offset in range((today - first).days):
            day = first + timedelta(days=offset)
            settlement = datetime.combine(day + timedelta(days=1), time.min, EASTERN)
            for account in self.ledger.accounts():
                if account.opened_at >= settlement or account.kind in {"ideal", "paper", "cash", "hold"}:
                    continue
                self.ledger.record_daily_financing(
                    account.account_id, day, settlement, self.settings.portfolio_margin_apr,
                    self.settings.portfolio_symbol_borrow_apr,
                    default_borrow_rate=self.settings.portfolio_borrow_apr,
                    intraday_accrual=self.settings.portfolio_intraday_financing,
                    margin_apr_tiers=self.settings.portfolio_margin_apr_tiers,
                )
        self.journal.set(financed_day=today.isoformat())

    def dashboard(self, now: datetime) -> dict:
        if self._dashboard_cache and now - self._dashboard_cache[0] < timedelta(seconds=3):
            return self._dashboard_cache[1]
        results, positions, orders, fills, latest = [], [], [], [], {}
        order_states, risk_events = {}, []
        by_id = {self.account_id(book): book for book in self.scenarios}
        for account in self.ledger.accounts():
            code = account.account_id.split(":", 1)[0]
            marks = self.ledger.net_worth_history(account.account_id, limit=30000)
            all_fills = self.ledger.fills(account.account_id)
            metrics = statistics(
                marks, all_fills, account.initial_usd, initial_cny=account.initial_cny,
                costs={name: getattr(account, name) for name in (
                    "slippage_usd", "commissions_usd", "margin_interest_usd", "borrow_fees_usd",
                    "forward_funding_usd", "conversion_fees_usd",
                )},
            )
            scenario = by_id.get(account.account_id)
            mark = fields(marks[-1]) if marks else None
            results.append({
                "account_id": account.account_id, "code": code,
                "label": scenario.label if scenario else account.account_id,
                "version": account.account_id.split(":", 1)[1],
                "initial_cny": account.initial_cny, "initial_usd": account.initial_usd,
                "initial_fx": account.initial_fx_cny_per_usd, "initial_fx_at": account.initial_fx_observed_at,
                "initial_fx_source": account.initial_fx_source, "mark": mark, **metrics,
            })
            positions.extend(fields(position) for position in self.ledger.positions(account.account_id))
            account_orders = self.ledger.orders(account.account_id)
            order_states.update({order.order_id: (order.status, order.status_reason) for order in account_orders})
            orders.extend(fields(order) for order in account_orders[-20:])
            risk_events.extend(
                fields(row) for row in self.ledger.journal(account.account_id, category="risk_event", limit=12)
            )
            recent_fills = [fields(fill) for fill in all_fills[-30:]]
            fills.extend(recent_fills)
            for fill in recent_fills:
                latest.setdefault(fill["order_id"], fill["at"])
        baseline = next((r for r in results if r["account_id"] == f"D:{self.version}"), {})
        for result in results:
            for currency in ("cny", "usd"):
                marks = result.get(f"daily_{currency}", {})
                market = baseline.get(f"daily_{currency}", {})
                matched = sorted(set(marks) & set(market))
                result[f"alpha_{currency}"] = None
                if len(matched) >= 2 and min(marks[matched[0]], market[matched[0]]) > 0:
                    first, last = matched[0], matched[-1]
                    result[f"alpha_{currency}"] = marks[last] / marks[first] - market[last] / market[first]
                result["currency_metrics"][currency.upper()].update(benchmark_metrics(marks, market))
        for result in results:
            result.pop("daily_cny")
            result.pop("daily_usd")
        decisions = self.journal.recent()
        latency = []
        for decision in decisions:
            state = order_states.get(decision["id"])
            if state:
                decision["status"], decision["detail"] = state
            filled = latest.get(decision["id"])
            if filled:
                decision["filled_at"] = filled.isoformat()
                latency.append((filled - datetime.fromisoformat(decision["first_seen_at"])).total_seconds())
        report = {
            "version": self.version, "controls": self.controls(), "feed": self.quotes.health(),
            "fx": fields(self.fx) if self.fx is not None else None, "health": dict(self.health), "execution": self.trade_status.copy(),
            "accounts": results, "positions": positions, "orders": sorted(
                orders, key=lambda order: order["submitted_at"], reverse=True,
            )[:40], "fills": sorted(fills, key=lambda fill: fill["at"], reverse=True)[:40],
            "events": self.journal.events(), "decisions": decisions,
            "risk_events": sorted(risk_events, key=lambda item: item["at"], reverse=True)[:60],
            "fill_latency_seconds": sum(latency) / len(latency) if latency else None,
        }
        self._dashboard_cache = now, report
        return report
