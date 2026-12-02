import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from common.config import Settings
from portfolio.decision import EventEvidence, Idea, decide
from portfolio.quotes import Quote
from portfolio.surprise_policy import assess_entry
from research.surprise import EmpiricalReturn, Evidence, ExecutionCosts, NormalizedValue

EVENT = datetime(2026, 6, 3, 15, tzinfo=UTC)
NOW = EVENT + timedelta(seconds=15)
IDEA = Idea("SPY", weight=Decimal(".9"))
EVIDENCE = EventEvidence(
    event_id="policy-1", source_urls=["https://www.federalregister.gov/d/2026-1"], published_at=EVENT,
    first_seen_at=EVENT, parsed_at=EVENT, inferred_at=EVENT, novelty=Decimal(".9"),
    relevance=Decimal(".95"), substantive=True, public_verified=True,
)
QUOTE = Quote("SPY", NOW, 99.99, 100.0, "alpaca_ws", "iex", True, 1, NOW, 1000, 1000, ("R",))


def research_packet(*, gross=.025, low=.015, maximum=.037, prior=15, actual=20, commission=.0002,
                    empirical_at=EVENT - timedelta(days=1), produced_at=NOW, direction="long"):
    cutoff = EVENT - timedelta(days=2)
    expectation = Evidence("observable", "tariff", NormalizedValue(prior, "percentage_points"), cutoff, cutoff, "fixture")
    measurement = Evidence("observable", "tariff", NormalizedValue(actual, "percentage_points"), EVENT, EVENT, "fixture")
    scale = Evidence("observable", "tariff", NormalizedValue(10, "percentage_points"), cutoff, cutoff, "fixture")
    empirical = EmpiricalReturn("matched_realized_returns", empirical_at, gross, 30, 40, "fixture",
                                "1d", "unclassified", direction, low, maximum)
    costs = ExecutionCosts(EVENT, "fixture", .0005, .0004, commission, 0., 0.)
    fixture = {"event_at": EVENT, "as_of": produced_at, "prior": asdict(expectation), "actual": asdict(measurement),
               "scale": asdict(scale), "empirical": asdict(empirical), "costs": asdict(costs)}
    proposal = {"execution_event": {"published_at": EVENT}, "research_surprise": {"SPY": {"1d": fixture}}}
    return json.loads(json.dumps(proposal, default=str))


def check(packet, idea=IDEA, **kwargs):
    return assess_entry(packet, EVIDENCE, idea, QUOTE, NOW, Decimal(2), Settings(_env_file=None, **kwargs))


def test_costs_negative_net_and_uncertainty_are_not_confirmed_entries():
    assert check(research_packet()).status == "evidence_backed"
    negative = check(research_packet(commission=.05))
    assert negative.status == "rejected" and negative.expected_net < 0
    assert negative.reason == "nonpositive_net_expectancy"
    assert check(research_packet(low=-.01)).status == "exploratory"
    assert check({}).expected_net is None
    assert check({}).status == "exploratory"
    ordinary = decide(account_id="baseline", version="v", payload=research_packet(commission=.05), evidence=EVIDENCE,
                      idea=IDEA, observed=NOW, quote=QUOTE, equity=Decimal(1000), leverage=Decimal(1),
                      size=Decimal(".10"), min_confidence=Decimal(".61"), benchmark_move=None, conservative=False)
    assert ordinary.action == "open_long" and ordinary.expected_return < 0


def test_expectations_direction_and_point_in_time_are_enforced():
    assert check(research_packet(prior=20)).reason == "observed_surprise_below_threshold"
    assert check(research_packet(produced_at=NOW + timedelta(microseconds=1))).status == "rejected"
    assert check(research_packet(empirical_at=EVENT + timedelta(seconds=1))).expected_net is None
    short = Idea("SPY", short=True, weight=Decimal("0.9"))
    assert check(research_packet(direction="long"), short).expected_net is None
    net = check(research_packet(direction="short"), short, portfolio_borrow_apr=Decimal(1))
    assert net.expected_net is not None and net.expected_net < check(research_packet()).expected_net
