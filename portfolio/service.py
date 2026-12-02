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
from portfolio.engine import ExecutionRejected, PortfolioEngine, RiskLimits
from portfolio.performance import benchmark_metrics, fields, statistics
from portfolio.portfolio_risk import estimate_risk, pit_observations
from portfolio.sizing import allocate, approved_probability, proposal_expectancy
from portfolio.supervision import backup_checkpoint, periodic
from portfolio.surprise_policy import assess_entry
from portfolio.types import ACTIVE_STATUSES, QUANTITY_STEP, OrderRequest
from quant.calendar import EASTERN, SessionClock
from research.pit import Availability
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
        *((Scenario("MKT2D", "SPY 每日再平衡 2x", "levered_daily", slippage, "SPY"),)
          if settings.portfolio_daily_levered_spy_enabled else ()),
        *((Scenario("SU", "Surprise Alpha", "surprise", slippage),)
          if settings.portfolio_surprise_enabled else ()),
        *((Scenario("SE", "Surprise Exploration", "surprise_exploration", slippage),)
          if settings.portfolio_surprise_exploration_enabled else ()),
        *((Scenario("DF", "Adaptive Alpha · 固定先验", "adaptive_fixed", slippage),)
          if settings.portfolio_adaptive_fixed_enabled else ()),
        *((Scenario("FC", "人民币现金", "cash_cny"),)
          if settings.portfolio_cash_cny_enabled else ()),
        *((Scenario("X", "线性合成远期", "synthetic_forward", slippage),)
          if settings.portfolio_synthetic_enabled else ()),
        *((Scenario("P", "Alpaca Paper", "paper"),) if settings.portfolio_paper_enabled
          and settings.portfolio_paper_key.get_secret_value()
          and settings.portfolio_paper_secret.get_secret_value() else ()),
    )


def risk_from_settings(settings) -> RiskLimits:
    intraday = settings.portfolio_intraday_leverage if settings.portfolio_leverage_enabled else Decimal(1)
    overnight = settings.portfolio_overnight_leverage if settings.portfolio_leverage_enabled else Decimal(1)
    return RiskLimits(
        intraday_leverage=intraday, overnight_leverage=overnight, max_symbol=settings.portfolio_symbol_limit,
        max_sector=settings.portfolio_sector_limit, maintenance_rate=settings.portfolio_maintenance_ratio,
        max_drawdown=settings.portfolio_drawdown_limit or None, max_quantity=settings.portfolio_max_order_quantity,
        quote_age=timedelta(seconds=settings.portfolio_max_quote_age_seconds),
        simulated_latency=timedelta(milliseconds=settings.portfolio_execution_delay_ms),
        close_assessment_minutes=settings.portfolio_close_assessment_minutes,
        close_restrict_minutes=settings.portfolio_close_restrict_minutes,
        close_reduce_minutes=settings.portfolio_close_reduce_minutes,
        symbol_initial_margin=settings.portfolio_symbol_initial_margin,
        symbol_maintenance_margin=settings.portfolio_symbol_maintenance_margin,
        risk_warning_drawdown=settings.portfolio_risk_warning_drawdown,
        recovery_max_gross=settings.portfolio_recovery_max_gross,
        recovery_loss_limit=settings.portfolio_recovery_loss_limit,
        maintenance_buffer=settings.portfolio_maintenance_buffer, max_positions=settings.portfolio_max_positions,
        min_cash_fraction=settings.portfolio_min_cash_fraction,
        max_spread_fraction=settings.portfolio_max_spread_fraction,
        trailing_stop_fraction=settings.portfolio_trailing_stop_fraction or None,
        benchmark_circuit_fraction=settings.portfolio_benchmark_circuit_fraction or None,
        benchmark_window_seconds=settings.portfolio_benchmark_window_seconds,
    )


def scenario_risk(scenario: Scenario, risk: RiskLimits) -> RiskLimits:
    if scenario.mode in {"hold", "cash", "cash_cny", "levered_hold", "levered_daily"}:
        cap = min(risk.intraday_leverage, risk.overnight_leverage, Decimal(2)) if scenario.mode in {"levered_hold", "levered_daily"} else ONE
        return replace(risk, intraday_leverage=cap, overnight_leverage=cap, max_symbol=cap, max_sector=cap,
                       max_drawdown=None, min_cash_fraction=ZERO, trailing_stop_fraction=None,
                       benchmark_circuit_fraction=None)
    if scenario.mode == "surprise_exploration":
        return replace(risk, intraday_leverage=ONE, overnight_leverage=ONE, max_symbol=min(risk.max_symbol, Decimal(".10")),
                       max_sector=min(risk.max_sector, Decimal(".10")), max_positions=1,
                       max_drawdown=min(risk.max_drawdown or Decimal(1), Decimal(".10")))
    if scenario.mode in {"unleveraged", "rules", "local", "core_satellite"}:
        return replace(risk, intraday_leverage=ONE, overnight_leverage=ONE)
    if scenario.mode == "margin_2x":
        return replace(risk, intraday_leverage=min(risk.intraday_leverage, Decimal(2)))
    return risk


class PortfolioService:
    def __init__(self, settings, ledger, journal, quotes, fx_provider, books: dict[str, object],
                 *, version: str | None = None, pit=None, shadow_pilots: bool = False,
                 account_bindings: dict[str, str] | None = None) -> None:
        self.settings = settings
        self.pit = pit
        self.archive = ExecutionArchive(pit, ledger, journal) if pit is not None else None
        self._last_quotes = {}
        self.ledger = ledger
        self.journal = journal
        self.quotes = quotes
        self.fx_provider = fx_provider
        self.engines = books
        self.standard_scenarios = scenarios(settings)
        self.shadow_pilots = shadow_pilots
        self._pilot_candidates = {}
        self._pilot_checked_at = None
        self.version = version or settings.portfolio_strategy_version
        self.account_bindings = account_bindings or {}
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
        self._risk_close_recorded = None
        self._risk_input_cache = None
        self._checkpoint_lock = asyncio.Lock()
        self.last_execution_at: datetime | None = None

    @property
    def scenarios(self) -> tuple[Scenario, ...]:
        return self.standard_scenarios + tuple(
            Scenario(f"SHADOW:{version}", f"Shadow · {version}", "shadow", self.settings.portfolio_slippage_bps)
            for version in sorted(self._pilot_candidates)
        )

    def account_id(self, scenario: Scenario) -> str:
        if scenario.mode == "shadow":
            return scenario.code
        return self.account_bindings.get(scenario.code, f"{scenario.code}:{self.version}")

    async def refresh_pilots(self, now: datetime) -> None:
        if not self.shadow_pilots or (self._pilot_checked_at and now - self._pilot_checked_at < timedelta(seconds=5)):
            return
        active = ()
        if self._registry.is_file():
            with Registry(self._registry) as registry:
                active = registry.shadow_candidates()
        self._pilot_candidates = {candidate.version: candidate for candidate in active}
        base = self.engines["DA"]
        living = {f"SHADOW:{candidate.version}" for candidate in active}
        existing = {a.account_id for a in self.ledger.accounts() if a.account_id.startswith("SHADOW:")}
        for identity in sorted(living | existing):
            if identity not in self.engines:
                self.engines[identity] = PortfolioEngine(
                    self.ledger, self.quotes, base.broker, account_ids=[identity], risk=base.risk,
                )
            if identity not in living and not self.engines[identity].flatten_pending and (
                self.ledger.positions(identity) or self.ledger.orders(identity, ACTIVE_STATUSES)
            ):
                await self.engines[identity].flatten(now)
        self._pilot_checked_at = now

    def start(self, bus, paths: tuple[Path, ...], *, stream: bool, actions=None) -> None:
        self.tasks = [
            asyncio.create_task(periodic(self.refresh_fx, 30, self.health, "fx"), name="portfolio:fx"),
            asyncio.create_task(periodic(self.step, 1, self.health, "execution"), name="portfolio:execution"),
            asyncio.create_task(periodic(lambda: self.consume(bus), 1, self.health, "consumer"), name="portfolio:bus"),
            asyncio.create_task(periodic(
                lambda: backup_checkpoint(self._checkpoint_lock, self.settings.data_dir, paths, datetime.now(UTC)),
                21_600, self.health, "backup",
            ), name="portfolio:backup"),
        ]
        if actions is not None:
            self.tasks.append(asyncio.create_task(periodic(
                lambda: actions.refresh(self.ledger, datetime.now(UTC)), 900, self.health, "corporate_actions",
            ), name="portfolio:corporate_actions"))
        if self.shadow_pilots:
            self.tasks.append(asyncio.create_task(periodic(
                self.rollback_on_risk, 60, self.health, "research_registry",
            ), name="portfolio:research_registry"))
        if stream:
            self.tasks.append(asyncio.create_task(periodic(self.quotes.run, 2, self.health, "stream")))

    async def rollback_on_risk(self) -> None:
        if not self._registry.is_file():
            return

        def inspect():
            with Registry(self._registry) as registry:
                return registry.automatic_rollback()

        outcome = await asyncio.to_thread(inspect)
        if outcome is not None:
            self._approval = None
            self._dashboard_cache = None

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
        present = {account.account_id: account for account in self.ledger.accounts()}
        for scenario in self.scenarios:
            identity = self.account_id(scenario)
            opened = present.get(identity)
            if opened is None:
                if scenario.mode == "paper" and not self.engines[scenario.code].paper_binding.verified:
                    continue
                opened = self.ledger.open_account(
                    identity, self.fx.rate, now, kind=scenario.mode,
                    source_url=self.fx.source_url, fx_observed_at=self.fx.timestamp,
                )
            if scenario.mode == "cash_cny" and not self.ledger.journal(identity, category="currency_conversion", limit=1):
                self.ledger.convert_currency(
                    identity, "cny_benchmark_initial", "USD", opened.initial_usd,
                    opened.initial_fx_cny_per_usd, opened.opened_at,
                    source_url=opened.initial_fx_source, fx_observed_at=opened.initial_fx_observed_at,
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
        async with self._checkpoint_lock:
            await self.execute_tick(current)
            if self.archive is not None:
                try:
                    self.archive.capture(now if now is not None else datetime.now(UTC))
                except Exception as exc:  # noqa: BLE001
                    self.health["execution_archive"] = type(exc).__name__
                else:
                    self.health.pop("execution_archive", None)

    async def execute_tick(self, now: datetime) -> None:
        records = []
        try:
            self.journal.expire(now, self.event_max_age)
            records = self.eligible(now)
        except Exception as exc:  # noqa: BLE001
            self.health["proposal_queue"] = type(exc).__name__
        else:
            self.health.pop("proposal_queue", None)
        held, reducing, working = [], [], []
        for account in self.ledger.accounts():
            held.extend(position.symbol for position in self.ledger.positions(account.account_id))
            for order in self.ledger.orders(account.account_id, ACTIVE_STATUSES):
                (reducing if order.reduce_only else working).append(order.symbol)
        requested = held + reducing + ["SPY", "QQQ"] + working
        requested.extend(row.ticker for _, evidence in records for row in evidence.exposures)
        pool = ()
        try:
            pool = await self.quotes.set_symbols(requested)
        except Exception as exc:  # noqa: BLE001
            self.health["subscriptions"] = type(exc).__name__
        else:
            unserved = set(held).difference(pool)
            if unserved:
                self.health["subscriptions"] = "unsubscribed_holdings:" + ",".join(sorted(unserved))
            else:
                self.health.pop("subscriptions", None)
        self.sample_indexes(now)
        fx = self.fx
        try:
            self.record_financing(now)
        except Exception as exc:  # noqa: BLE001
            self.health["financing"] = type(exc).__name__
        else:
            self.health.pop("financing", None)
        entry_dependencies = ("execution_archive", "quote_archive", "proposal_queue", "subscriptions", "financing")
        permit_entries = not any(key in self.health for key in entry_dependencies)
        await self.manage_controls(now, fx, permit_entries=permit_entries)
        self.last_execution_at = now
        try:
            await self.archive_quotes(now, pool)
        except Exception as exc:  # noqa: BLE001
            self.health["quote_archive"] = type(exc).__name__
            return
        self.health.pop("quote_archive", None)
        if fx is None or not permit_entries or self.journal.get("paused", False):
            return
        await self.refresh_pilots(now)
        self.activate(now)
        for scenario in self.scenarios:
            if scenario.reference_symbol:
                await self.buy_benchmark(scenario, now)
        if records:
            self._approval = self.champion()
        for payload, evidence in records:
            complete = True
            for scenario in self.scenarios:
                if scenario.mode not in {"cash", "cash_cny", "hold", "levered_hold", "levered_daily"}:
                    complete = await self.consider(scenario, payload, evidence, now) and complete
            if complete:
                self.journal.finish(evidence.event_id, "evaluated")

    async def archive_quotes(self, now: datetime, pool) -> None:
        if self.pit is not None:
            candidates = (self.quotes.observed(symbol, now) for symbol in pool)
            changed = []
            for quote in candidates:
                if quote is None:
                    continue
                revision = (quote.timestamp, quote.timestamp_ns, quote.source, quote.feed, quote.realtime,
                            quote.bid, quote.ask, quote.bid_size, quote.ask_size, quote.conditions)
                if self._last_quotes.get(quote.ticker) != revision:
                    changed.append((quote, revision))
            if changed:
                await asyncio.to_thread(self.pit.put_quotes, [quote for quote, _ in changed])
                self._last_quotes.update({quote.ticker: revision for quote, revision in changed})
            await asyncio.to_thread(self.archive_risk_close, now, pool)

    def archive_risk_close(self, now: datetime, pool) -> None:
        if self.pit is None or not pool:
            return
        label = now.astimezone(EASTERN).date()
        if self._risk_close_recorded == label or not self.clock.calendar.is_session(label.isoformat()):
            return
        _, close = self.clock._bounds(label)
        if not close <= now <= close + timedelta(seconds=20):
            return
        observed = self.pit.quotes_as_of(
            now, symbols=pool, start=close - timedelta(seconds=5), end=close,
            data_source="alpaca_ws", latest_only=True,
        )
        if not observed:
            return
        previous = self.clock.previous_close(close)
        for row in observed:
            if not row.realtime or not (0 < row.bid <= row.ask and row.bid_size and row.ask_size):
                continue
            key = f"{row.ticker}:{label.isoformat()}"
            if self.pit.as_of("risk.close", key, now):
                continue
            midpoint = (decimal(row.bid) + decimal(row.ask)) / 2
            source = Availability(close, max(close, row.received_at), now, row.source, "close-bbo-v1")
            self.pit.put_version("risk.close", key, {"price": str(midpoint), "quote_version": row.version_id}, source)
            previous_key = f"{row.ticker}:{previous.astimezone(EASTERN).date().isoformat()}"
            base = self.pit.as_of("risk.close", previous_key, now)
            if base is not None and not self.pit.as_of("risk.returns", key, now):
                old_price = decimal(base.payload["price"])
                if old_price > ZERO:
                    change = midpoint / old_price - ONE
                    # An unusually large raw move needs a validated corporate-action basis.
                    if abs(change) <= Decimal(".40"):
                        self.pit.put_version("risk.returns", key, {
                            "symbol": row.ticker, "period_end": close.isoformat(), "return": str(change),
                            "basis": "paired_unadjusted_pre_close_bbo", "quotes": [base.version_id, row.version_id],
                        }, source)
        self._risk_input_cache = None
        self._risk_close_recorded = label

    def _risk_inputs(self, now: datetime):
        if self.pit is None:
            return ()
        if (self._risk_input_cache and timedelta(0) <= now - self._risk_input_cache[0] < timedelta(minutes=10)):
            return self._risk_input_cache[1]
        data = pit_observations(self.pit, now)
        self._risk_input_cache = now, data
        return data

    def adaptive_risk(self, account_id, idea, evidence, equity, now, payload):
        weights, sectors = {}, {}
        if equity > ZERO:
            for position in self.ledger.positions(account_id):
                current = self.quotes.fillable(position.symbol, now, self.quote_max_age)
                if current is None:
                    continue
                mark = decimal(current.bid if position.quantity > ZERO else current.ask)
                weights[position.symbol] = position.quantity * position.multiplier * mark / equity
                sectors[position.symbol] = position.sector or "unknown"
        candidate = -self.settings.portfolio_base_size if idea.short else self.settings.portfolio_base_size
        existing = weights.copy()
        weights[idea.symbol] = weights.get(idea.symbol, ZERO) + candidate
        sectors[idea.symbol] = idea.sector
        forecast = estimate_risk(weights, self._risk_inputs(now), now, sectors=sectors,
                                 target_volatility=Decimal(".12"))
        gross = sum((abs(weight) for weight in existing.values()), ZERO)
        exposure_in_sector = sum((abs(weight) for symbol, weight in existing.items()
                                  if sectors[symbol] == idea.sector), ZERO)
        concentration = min(ONE, exposure_in_sector / self.settings.portfolio_sector_limit)
        covariance = forecast.covariance
        correlation = Decimal(".65") if not covariance else ZERO
        if covariance and existing:
            asset = covariance[idea.symbol]
            variance = sum(float(a * b) * covariance[x][y] for x, a in existing.items() for y, b in existing.items())
            denominator = max(0., variance * asset[idea.symbol]) ** .5
            if denominator > 0:
                joint = sum(float(weight) * asset[symbol] for symbol, weight in existing.items())
                correlation = min(ONE, max(ZERO, decimal(joint / denominator * (1 if candidate > ZERO else -1))))
        cluster = str(payload.get("execution_event", {}).get("policy_cluster_id") or evidence.event_id)
        exposure_ids = {}
        for lot in self.ledger.lots(account_id):
            fill = self.ledger.fill_by_id(account_id, lot.lot_id)
            if fill is not None:
                event_id = self.ledger.order(fill.order_id).event_id
                if event_id:
                    exposure_ids.setdefault(lot.symbol, set()).add(self.journal.policy_cluster(event_id))
        same_cycle = sum((abs(existing[symbol]) for symbol, identities in exposure_ids.items()
                          if symbol in existing and cluster in identities), ZERO)
        cycle_share = min(ONE, same_cycle / gross) if gross else ZERO
        policy = payload.get("policy_risk") or {}
        uncertainty = Decimal(".65")
        policy_source = "conservative_prior"
        try:
            known = datetime.fromisoformat(policy["available_at"])
            if (known <= now and policy["kind"] == "measured_matched_outcomes"
                    and int(policy["independent_clusters"]) >= 20 and policy["source"]):
                probability = decimal(policy["implementation_probability"], Decimal(-1))
                reversal = decimal(policy["reversal_rate"], Decimal(-1))
                if ZERO <= probability <= ONE and ZERO <= reversal <= ONE:
                    uncertainty = max(reversal, 4 * probability * (ONE - probability))
                    policy_source = str(policy["source"])
        except (TypeError, KeyError, ValueError, OverflowError):
            pass
        scale = forecast.risk_scale * (ONE - concentration / 2) * (ONE - cycle_share / 2)
        details = forecast.as_dict() | {
            "candidate_correlation": correlation, "sector_budget_utilization": concentration,
            "same_event_exposure_fraction": cycle_share, "policy_uncertainty": uncertainty,
            "policy_risk_source": policy_source, "combined_scale": scale,
        }
        return uncertainty, correlation, scale, details

    async def manage_controls(self, now: datetime, fx, *, permit_entries: bool = True) -> None:
        pause = bool(self.journal.get("paused", False))
        requested_flatten = bool(self.journal.get("flatten", False))
        requested_cancel = bool(self.journal.get("cancel", False))
        for code, engine in self.engines.items():
            engine.set_paused(pause or not permit_entries)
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
            "leveraged", "ideal", "sensitivity", "paper", "synthetic_forward", "adaptive", "adaptive_fixed", "shadow", "surprise", "margin_2x", "levered_hold", "levered_daily",
        } and self.settings.portfolio_leverage_enabled:
            # Longer-horizon ideas start under overnight limits. One-hour ideas may use the intraday limit.
            leverage = self.settings.portfolio_overnight_leverage
            if self.session(now) == "regular":
                leverage = self.settings.portfolio_intraday_leverage
        if scenario.mode in {"margin_2x", "levered_hold", "levered_daily"}:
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
        code = account_id if account_id.startswith("SHADOW:") else account_id.split(":", 1)[0]
        engine = self.engines.get(code)
        return engine.capital(account_id, now) if engine else None

    def approve_recovery(self, account_id: str, reviewer: str, reason: str, at: datetime, *, retire: bool = False) -> dict:
        code = account_id if account_id.startswith("SHADOW:") else account_id.split(":", 1)[0]
        engine = self.engines.get(code)
        if engine is None:
            raise ValueError("Unknown account")
        try:
            if retire:
                result = engine.retire_account(account_id, at, reviewer=reviewer, reason=reason)
            else:
                result = engine.approve_recovery(account_id, at, reviewer=reviewer, reason=reason, fx=self.fx)
        except KeyError:
            raise ValueError("Unknown account") from None
        self._dashboard_cache = None
        return fields(result)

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
                risk_details = None
                quality = None
                size = self.settings.portfolio_base_size
                if scenario.mode in {"surprise", "surprise_exploration"} and not reversal:
                    quality = assess_entry(payload, evidence, idea, quote, now, limit, self.settings)
                    if scenario.mode == "surprise_exploration":
                        limit, size = ONE, min(size, Decimal(".025"))
                pilot = self._pilot_candidates.get(scenario.code.removeprefix("SHADOW:")) if scenario.mode == "shadow" else None
                strategy_version = f"shadow:{pilot.version}" if pilot else self.version
                min_confidence = Decimal(".65") if conservative else Decimal(".61")
                if scenario.mode in {"adaptive", "adaptive_fixed", "shadow"} and not reversal:
                    approval = pilot or self._approval
                    bid, ask = decimal(quote.bid), decimal(quote.ask)
                    spread = (ask - bid) / ((ask + bid) / 2)
                    mark = self.ledger.net_worth_history(account, limit=1)
                    drawdown = abs(mark[-1].drawdown) if mark else ZERO
                    expected, sample_count, volatility = proposal_expectancy(payload, idea.symbol, idea.horizon,
                                                                             idea.short, spread, observed_at=now)
                    scale = ONE
                    correlation = Decimal(".35")
                    uncertainty = Decimal(".30") if evidence.substantive else Decimal(".65")
                    if scenario.mode != "adaptive_fixed":
                        uncertainty, correlation, scale, risk_details = self.adaptive_risk(
                            account, idea, evidence, equity, now, payload,
                        )
                    score = signal_confidence(payload, evidence, idea, self.benchmark_move())
                    model_version = (payload.get("inference") or {}).get("model_version")
                    calibrated = approved_probability(
                        self.settings.data_dir, approval.calibration_sha256 if approval else None,
                        model_version, score, now,
                    )
                    allocation = allocate(
                        cap=limit, expected_net=expected, independent_samples=sample_count,
                        calibrated_confidence=calibrated, return_volatility=volatility,
                        spread=spread, drawdown=drawdown, vix=decimal(payload.get("vix")) or None,
                        policy_uncertainty=uncertainty, horizon=idea.horizon, risk_correlation=correlation,
                    )
                    limit, allocation_reason = allocation.leverage * scale, allocation.reason
                    if approval is not None:
                        limit *= approval.challenger_scale
                        min_confidence = max(min_confidence, approval.min_confidence)
                        if pilot is None:
                            strategy_version += "+" + approval.version
                decision = decide(
                    account_id=account, version=strategy_version, payload=payload, evidence=evidence, idea=idea,
                    observed=now, quote=quote, equity=equity, leverage=limit, size=size,
                    min_confidence=min_confidence,
                    benchmark_move=self.benchmark_move(), conservative=conservative, rules_only=scenario.mode == "rules",
                    flatten=reversal, block_chase_risk=self.settings.portfolio_block_chase_risk,
                )
                decision.risk_estimate = risk_details
                if quality is not None:
                    decision.research_signal = quality.details()
                    decision.expected_return = quality.expected_net
                    required = "exploratory" if scenario.mode == "surprise_exploration" else "evidence_backed"
                    if quality.status != required:
                        decision.action, decision.position_size = "skip", ZERO
                    decision.decision_reason += " / " + quality.reason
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
        if self.session(now) != "regular" or scenario.code in self.health:
            return
        daily = scenario.mode == "levered_daily"
        label = now.astimezone(EASTERN).date()
        if daily:
            _, close = self.clock._bounds(label)
            if not close - timedelta(minutes=30) <= now < close - timedelta(minutes=15):
                return
        previous_orders = [order for order in self.ledger.orders(account_id)
                           if order.event_id and order.event_id.startswith("benchmark:")]
        if any(order.status in ACTIVE_STATUSES for order in previous_orders):
            return
        benchmark_id = "benchmark:" + label.isoformat()
        if not daily and previous_orders:
            benchmark_id = previous_orders[0].event_id
        attempts = [order for order in previous_orders if order.event_id == benchmark_id
                    or order.event_id.startswith(benchmark_id + ":")]
        quote = self.quotes.fillable(symbol, now, self.quote_max_age)
        if quote is None:
            return
        account = self.ledger.account(account_id)
        stamp = account.opened_at
        leverage, _ = self.treatment(scenario, now)
        size = Decimal(".45") if scenario.mode == "core_satellite" else Decimal(".995")
        try:
            budget = await self.engines[scenario.code].buying_power(account_id, symbol, "benchmark", now, leverage)
        except (ExecutionRejected, RuntimeError):
            return
        ask, bid = decimal(quote.ask), decimal(quote.bid)
        target_key = f"benchmark_target:{account_id}"
        stored = self.journal.get(target_key) or {}
        target = decimal(stored["shares"]) if stored.get("cycle") == benchmark_id else None
        if daily:
            equity = self.equity(account_id, now)
            if equity is None or equity <= ZERO:
                return
            held = next((position.quantity for position in self.ledger.positions(account_id)
                         if position.symbol == symbol), ZERO)
            if target is None:
                target = (equity * min(leverage, budget.effective_leverage) * size / ask).quantize(
                    QUANTITY_STEP, rounding=ROUND_DOWN,
                )
        else:
            held = sum((max(ZERO, order.filled_quantity) for order in attempts), ZERO)
            if target is None:
                target = attempts[0].quantity if attempts else (
                    min(account.initial_usd * size * leverage, budget.capacity * Decimal(".99")) / ask
                ).quantize(QUANTITY_STEP, rounding=ROUND_DOWN)
        if target <= ZERO:
            return
        if stored.get("cycle") != benchmark_id:
            self.journal.set(**{target_key: {"cycle": benchmark_id, "shares": str(target)}})
        desired = target - held
        sell = desired < ZERO and daily
        if sell:
            quantity = min(held, -desired).quantize(QUANTITY_STEP, rounding=ROUND_DOWN)
        else:
            quantity = min(desired, budget.capacity * Decimal(".99") / ask).quantize(QUANTITY_STEP, rounding=ROUND_DOWN)
        if quantity <= ZERO:
            return
        if attempts:
            benchmark_id += f":{len(attempts)}"
        decision = Decision(
            id=decision_id(account_id, benchmark_id, symbol), account_id=account_id, event_id=benchmark_id,
            event_type="benchmark", source_urls=[], published_at=stamp, first_seen_at=stamp, parsed_at=stamp,
            inferred_at=stamp, decided_at=now, symbol=symbol, action="exit" if sell else "open_long",
            leverage=leverage, confidence=ONE, catalyst_strength=ZERO, expected_horizon="hold", expected_return=None,
            invalidation_conditions=[], entry_conditions=["Fresh quote in configured NYSE window"], exit_conditions=[],
            position_size=quantity, decision_reason=f"Daily 2x target {symbol}" if daily else f"Buy and hold {symbol}",
            strategy_version=self.version, sector="benchmark", stop_loss_pct=ZERO, price_hint=bid if sell else ask,
        )
        self.journal.prepare(decision)
        await self.submit(scenario, decision, quote, sell, now)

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
                if account.opened_at >= settlement or account.kind in {"ideal", "paper", "cash", "cash_cny", "hold"}:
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
        baseline_id = self.account_bindings.get("D", f"D:{self.version}")
        benchmark_invested_at = None
        for account in self.ledger.accounts():
            code = account.account_id.split(":", 1)[0]
            marks = self.ledger.net_worth_history(account.account_id, limit=480)
            all_fills = self.ledger.fills(account.account_id)
            if account.account_id == baseline_id:
                benchmark_invested_at = next(
                    (fill.at for fill in all_fills if fill.symbol == "SPY" and fill.quantity > ZERO), None,
                )
            metrics = statistics(
                marks, all_fills, account.initial_usd, initial_cny=account.initial_cny,
                days=self.ledger.performance_days(account.account_id), opened_at=account.opened_at,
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
                "benchmark_style": {"MKT2": "initial_financed_buy_and_hold",
                                    "MKT2D": "daily_2x_target_before_close"}.get(code),
                "benchmark_invested_at": benchmark_invested_at if account.account_id == baseline_id else None,
                "version": self.version if scenario and scenario.mode != "shadow" else account.account_id.split(":", 1)[1],
                "account_version": account.account_id.split(":", 1)[1],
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
        baseline = next((r for r in results if r["account_id"] == baseline_id), {})
        benchmark_start = benchmark_invested_at.astimezone(EASTERN).date().isoformat() if benchmark_invested_at else None
        for result in results:
            for currency in ("cny", "usd"):
                marks = result.get(f"daily_{currency}", {})
                market = {day: value for day, value in baseline.get(f"daily_{currency}", {}).items()
                          if benchmark_start and day >= benchmark_start}
                matched = sorted(set(marks) & set(market))
                result[f"alpha_{currency}"] = None
                if len(matched) >= 2 and min(marks[matched[0]], market[matched[0]]) > 0:
                    first, last = matched[0], matched[-1]
                    result[f"alpha_{currency}"] = marks[last] / marks[first] - market[last] / market[first]
                currency_report = result["currency_metrics"][currency.upper()]
                relative = benchmark_metrics(marks, market)
                if currency_report["annualization_status"] == "nonpositive_equity":
                    relative.update(beta=None, alpha_annualized_linear=None, status="nonpositive_equity")
                currency_report.update(relative)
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
            "version": self.version, "software_version": "0.2.1", "controls": self.controls(), "feed": self.quotes.health(),
            "as_of": now, "last_execution_at": self.last_execution_at,
            "working_order_count": sum(status in ACTIVE_STATUSES for status, _ in order_states.values()),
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
