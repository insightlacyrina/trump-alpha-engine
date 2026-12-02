from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from app.evidence import find_evidence
from app.state import State
from common.models import RawEvent, Review, Strategy, Verification
from funnel.tariffs import rule_exposures
from llm_router.context import (
    OFFICIAL_HOSTS,
    clean_text,
    cloud_public,
    compact,
    public_url,
    strategy_prompts,
    verification_prompts,
)
from llm_router.provider import MODEL
from llm_router.quota import EASTERN
from llm_router.router import Router
from research.allocation import inference_value
from research.exposure import ExposurePath, ExposureResearch
from research.pit import Availability
from research.surprise import (
    BookObservation,
    EmpiricalReturn,
    Evidence,
    ExecutionCosts,
    MarketContext,
    ReturnWindow,
    analyze_surprise,
    normalize_number,
)

LOGGER = logging.getLogger(__name__)


def terms_vector(text: str) -> list[float]:
    vector = [0.0] * 384
    for term in re.findall(r"[^\W_]+", text.casefold(), re.UNICODE):
        digest = hashlib.blake2s(term.encode(), digest_size=4).digest()
        index = int.from_bytes(digest[:3], "big") % 384
        vector[index] += 1 if digest[3] & 1 else -1
    norm = math.sqrt(sum(item * item for item in vector)) or 1
    return [item / norm for item in vector]


def public_history(hit: dict, approved_hosts: set[str]) -> bool:
    url = urlsplit(str(hit.get("url", "")))
    return (hit.get("collector_verified") is True and hit.get("public_verified") is True
            and url.scheme == "https" and url.hostname in OFFICIAL_HOSTS | approved_hosts)


class Pipeline:
    def __init__(
        self, *, state: State, parser, funnel, graph, vector, quant, router: Router,
        client: httpx.AsyncClient, batch_seconds: int, cloud_fraction: int, trusted_hosts: set[str],
        use_bge: bool, use_network: bool = True, replay: bool = False, pit=None,
        collector_origin: Callable[[RawEvent], bool] | None = None,
    ) -> None:
        self.state = state
        self.parser = parser
        self.funnel = funnel
        self.graph = graph
        self.vector = vector
        self.quant = quant
        self.router = router
        self.client = client
        self.batch_seconds = batch_seconds
        self.cloud_fraction = cloud_fraction
        self.trusted_hosts = trusted_hosts
        self.use_bge = use_bge
        self.use_network = use_network
        self.replay = replay
        self.collector_origin = collector_origin
        self.pit = pit
        self.exposure_research = ExposureResearch(pit) if pit is not None else None
        if self.exposure_research is not None and not replay:
            self.quant.study_observer = self.observe_exposure

    async def dense(self, text: str) -> list[float]:
        if self.use_bge:
            vector = await self.funnel.embed(text)
            if vector is None:
                raise ValueError("Configured BGE model did not yield an embedding")
            return vector
        return terms_vector(text)

    async def tick(self, now: datetime) -> None:
        for row in self.state.pending("raw", now):
            try:
                await self.stage(RawEvent.model_validate_json(row["raw"]), now)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Raw event %s deferred (%s)", row["id"], type(exc).__name__)
                self.state.failure(row, type(exc).__name__, now)
        self.state.admit(now, self.cloud_fraction)
        for row in self.state.pending("analysis", now):
            try:
                await self.analyze(row, now)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Analysis %s deferred (%s)", row["id"], type(exc).__name__)
                self.state.failure(row, type(exc).__name__, now)

    async def stage(self, event: RawEvent, now: datetime) -> None:
        originated = await self.has_collector_origin(event)
        if not originated:
            event = event.model_copy(update={"metadata": {"local_only": True}, "priority": None})
        event = await self.parser.parse(event)
        if not self.replay:
            now = datetime.now(UTC)
        parsed_at = now
        meta = event.metadata
        if originated and self.pit is not None and event.published_at <= parsed_at and event.received_at <= parsed_at:
            availability = Availability(
                published_at=event.published_at, received_at=event.received_at, available_at=parsed_at,
                data_source=event.source, data_version="parsed-policy-v1", source_url=public_url(event.url),
            )
            await asyncio.to_thread(self.archive_document, event, availability)
        if meta.get("graph_only"):
            await asyncio.to_thread(
                self.graph.record_oge, event.id, event.url, event.published_at, event.text,
                int(meta.get("legal_lag_min", 30)), int(meta.get("legal_lag_max", 45)),
                meta.get("verified_holdings"),
            )
            self.state.finish(event.id, now, {
                "kind": "graph_only", "title": event.title, "url": event.url, "source": event.source,
                "published_at": event.published_at.isoformat(),
                "execution_event": event_execution(event, parsed_at, now, disclosure_screen(meta), disclosure_exposures(meta)),
            })
            return
        if meta.get("timestamp_precision") == "date":
            fresh = self.replay or now.astimezone(EASTERN).date() == event.published_at.astimezone(EASTERN).date()
        else:
            fresh = self.replay or timedelta(minutes=-5) <= now - event.published_at <= timedelta(hours=6)
        disposition = await self.funnel.assess(event, allow_local_reasoning=fresh and not meta.get("historical_only"))
        screened = disposition.signal
        if screened is None:
            self.state.finish(event.id, now, {"kind": disposition.reason, "title": event.title}, countable=fresh and not disposition.duplicate)
            return
        data = screened.model_dump(mode="json")
        preliminary = meta.get("document_stage") == "public_inspection"
        if meta.get("confirmation_required") or preliminary:
            data["priority"] = "P1"
        themes = self.graph.themes_for(event.title + "\n" + event.text)
        data["themes"] = sorted(set(data["themes"]) | set(themes))
        dense = await self.dense(event.title + "\n" + event.text[:9000])
        public = originated and cloud_public(event, self.trusted_hosts)
        if public:
            await asyncio.to_thread(
                self.vector.upsert, event.id, event.title + "\n" + event.text[:9000], dense,
                {"title": event.title, "url": event.url, "occurred_at": event.published_at,
                 "public_verified": True, "collector_verified": True, "document_stage": meta.get("document_stage"),
                 "available_at": parsed_at},
            )
        else:
            # Private and unsupported records stay in the local workflow and never join cloud-retrieved history.
            await asyncio.to_thread(
                self.vector.upsert, event.id, event.title + "\n" + event.text[:9000], dense,
                {"title": event.title, "occurred_at": event.published_at, "public_verified": False, "available_at": parsed_at},
            )
        rows = await asyncio.to_thread(self.graph.two_hop, data["themes"])
        exact_policy_event = (
            event.topic == "raw.policy" and data["substantive_policy"] and public and not preliminary
            and meta.get("timestamp_precision") == "timestamp"
        )
        regime = "unclassified"
        if self.exposure_research is not None and rows:
            rows, estimates = await asyncio.to_thread(
                self.archive_graph, event, rows, parsed_at, exact_policy_event, regime,
            )
            data["exposure_research"] = estimates
        if exact_policy_event:
            research = instruments(rows, maximum=5)
            if research:
                await self.quant.schedule_event_study(event.id, research, event.published_at, tags=data["themes"])
        if meta.get("historical_only") or not fresh or data["priority"] == "P2":
            self.state.finish(event.id, now, {"kind": "indexed", "title": event.title,
                                              "priority": data["priority"]}, countable=fresh)
            return
        data["public_evidence"] = public
        data["execution_parsed_at"] = parsed_at.isoformat()
        rules, tariff_movement = rule_exposures(event, rows)
        if tariff_movement is not None:
            data["tariff_rule_movement"] = tariff_movement
        data["execution_exposures"] = [
            {name: row.get(name) for name in ("ticker", "sector", "direction", "weight")}
            for row in rules[:30]
        ]
        data["inference_value"] = inference_value(data, rows, public=public).record()
        self.state.screen(event, data, now, self.batch_seconds, public)

    async def has_collector_origin(self, event: RawEvent) -> bool:
        if self.collector_origin is not None:
            return await asyncio.to_thread(self.collector_origin, event)
        return self.replay and not self.use_network

    def archive_document(self, event: RawEvent, availability: Availability) -> None:
        previous = self.pit.as_of("policy.documents", event.id, availability.available_at)
        if previous is None:
            self.pit.put_version("policy.documents", event.id, event.model_dump(mode="json"), availability)
        lineage = event.metadata.get("document_key")
        if isinstance(lineage, str) and lineage and event.topic == "raw.policy":
            payload = {"event_id": event.id, "title": event.title, "stage": event.metadata.get("document_stage"),
                       "correction_of": event.metadata.get("correction_of"),
                       "document_prior_id": event.metadata.get("document_prior_id"),
                       "sha256": hashlib.sha256(event.text.encode()).hexdigest()}
            prior = self.pit.as_of("policy.document_lineage", lineage, availability.available_at)
            if prior and prior.payload.get("stage") == "published" and payload["stage"] == "public_inspection":
                return
            if prior is None or (prior.payload != payload and prior.available_at < availability.available_at):
                self.pit.put_version(
                    "policy.document_lineage", lineage, payload, availability,
                    supersedes=prior.version_id if prior else None,
                )

    def archive_graph(
        self, event: RawEvent, rows: list[dict], at: datetime, schedule_study: bool, regime: str,
    ) -> tuple[list[dict], list[dict]]:
        archive = self.exposure_research
        assert archive is not None
        paths = [ExposurePath.from_graph(row) for row in rows]
        priors = archive.capture_paths(paths, Availability(at, at, at, "kuzu", "manual-prior-v2"))
        past = {
            (properties["path_key"], properties["horizon"]): version
            for version in archive.as_of(event.published_at, regime=regime)
            if (properties := version.payload["properties"])["status"] == "observed_cluster_sample"
        }
        annotations = []
        ranked = []
        for row, path, prior in zip(rows, paths, priors, strict=True):
            parent = past.get((path.key, "1d"))
            if parent and parent.payload["properties"]["prior_version_id"] != prior.version_id:
                parent = None
            weight = parent.payload["properties"]["rank_weight"] if parent else path.seed_weight
            ranked.append({**row, "weight": weight, "seed_weight": path.seed_weight})
            for horizon in ("1h", "1d", "5d"):
                version = past.get((path.key, horizon))
                if version is not None and version.payload["properties"]["prior_version_id"] == prior.version_id:
                    value = version.payload["properties"]
                    annotations.append({
                        "path_key": path.key, "ticker": path.ticker, "horizon": horizon, "regime": regime,
                        "weight": value["rank_weight"], "shrunk_car": value["shrunk_car"],
                        "sample_size": value["sample"]["observations"], "clusters": value["sample"]["clusters"],
                        "effective_clusters": value["sample"]["effective_clusters"],
                        "version_id": version.version_id, "available_at": version.available_at.isoformat(),
                    })
        ranked.sort(key=lambda row: -row["weight"])
        if schedule_study and not self.replay and event.published_at <= at and event.received_at <= at:
            cluster = str(event.metadata.get("policy_cluster_id") or event.metadata.get("document_key") or event.id)
            archive.link_event(
                event.id, cluster, regime, priors, set(instruments(ranked, maximum=5)),
                Availability(
                    event.published_at, event.received_at, at, event.source, "policy-path-membership-v1",
                    event_at=event.published_at, source_url=public_url(event.url),
                ),
            )
        return ranked, annotations

    async def observe_exposure(
        self, job: dict, observations: dict[str, tuple[datetime, float]], captured_at: datetime,
    ) -> None:
        if self.exposure_research is not None:
            await asyncio.to_thread(
                self.exposure_research.observe_outcomes, job["event_id"], job["ticker"], observations,
                observed_at=captured_at, data_source=self.quant.source,
            )

    async def analyze(self, row, now: datetime) -> None:
        event = RawEvent.model_validate_json(row["parsed"])
        original = RawEvent.model_validate_json(row["raw"])
        screen = json.loads(row["screen"])
        public = (screen.get("public_evidence") is True
                  and cloud_public(event, self.trusted_hosts)
                  and cloud_public(original, self.trusted_hosts)
                  and (event.id, event.topic, event.source, event.url) == (original.id, original.topic, original.source, original.url)
                  and await self.has_collector_origin(original))
        if screen.get("public_evidence") is True and not public:
            self.state.finish(event.id, now, {"kind": "source_verification_unavailable", "title": event.title})
            return
        admitted = bool(row["admitted"]) and public and self.use_network and not self.replay
        priority = screen["priority"]
        preliminary = event.metadata.get("document_stage") == "public_inspection"
        if preliminary:
            priority = "P1"

        async def recall() -> list[dict]:
            text = event.title + "\n" + event.text[:9000]
            dense = await self.dense(text)
            results = await asyncio.to_thread(self.vector.search, text, dense, 15,
                                                as_of=event.published_at, known_at=now, exclude_event_id=event.id, public_only=True)
            return [hit for hit in results if public_history(hit, self.trusted_hosts)][:3]

        async def graph_and_snapshot() -> tuple[list[dict], list[str], dict]:
            graph = await asyncio.to_thread(self.graph.two_hop, screen["themes"])
            symbols = instruments(graph)
            quote = await self.quant.market_context(
                list(dict.fromkeys([*symbols, self.quant.benchmark])), as_of=now if self.replay else None,
            ) if symbols else {}
            return graph, symbols, quote

        draft = self.state.analysis(event.id)
        if preliminary and draft is not None and "strategy" in draft:
            self.state.finish(event.id, now, {"kind": "public_inspection", "title": event.title})
            return
        verification = None
        if draft is None and priority == "P1":
            hits = await recall()
            evidence = await find_evidence(
                event, self.client, hits, now, use_network=self.use_network and screen["public_evidence"],
            )
            prompt, local_prompt = verification_prompts(event, evidence)
            fallback = Verification(summary="Available official evidence did not establish this claim.",
                                    status="unverified", citations=[])
            route = await self.router.run(event.id, prompt, local_prompt, fallback, level="low",
                                          admitted=admitted)
            citations = {source["url"] for source in evidence}
            verified = route.output
            if verified.status != "unverified" and not verified.citations or any(url not in citations for url in verified.citations):
                verified = fallback
            verification = {"verification": verified.model_dump(), "backend": route.backend, "reason": route.reason,
                            "inference": route.metadata()}
            opportunity = screen.get("inference_value", {}).get("trading_opportunity", 0)
            novelty = screen.get("inference_value", {}).get("information_novelty", 0)
            if preliminary or verified.status != "confirmed" or opportunity < .35 or novelty < .35:
                draft = verification
        if draft is None:
            hits, (graph, symbols, quote) = await asyncio.gather(recall(), graph_and_snapshot())
            market_arrived_at = now if self.replay else datetime.now(UTC)
            hit_ids = [hit["event_id"] for hit in hits]
            car = await asyncio.to_thread(self.quant.store.event_studies, hit_ids, now)
            prompt, local_prompt, tokens = strategy_prompts(event, now, graph, hits, car, quote)
            fallback = Strategy(
                summary=event.title, rhetoric_probability=0.15 if screen["substantive_policy"] else 0.7,
                implementation_probability=0.6 if screen["substantive_policy"] else 0.25,
                implementation_reason="Local rule estimate from document stage and screened policy substance.",
                bull_case="A signed, enforceable measure can create relative beneficiaries along the documented supply chain.",
                bear_case="Implementation may be delayed, narrowed, reversed, or subject to exemptions.",
                falsifiers=["Official rescission, court stay, delayed effective date, or explicit exemption."], trades=[],
            )
            route = await self.router.run(event.id, prompt, local_prompt, fallback, level="extra_high",
                                          admitted=admitted and priority == "P0")
            strategy = route.output.model_copy(update={
                "trades": [trade for trade in route.output.trades if trade.ticker in symbols],
            })
            draft = {
                "strategy": strategy.model_dump(), "backend": route.backend, "reason": route.reason,
                "inference": route.metadata(),
                "context_token_estimate": tokens, "similar_event_ids": hit_ids,
                "issued_at": (now if self.replay else datetime.now(UTC)).isoformat(),
            }
            if self.pit is not None and screen["public_evidence"] and event.published_at <= market_arrived_at:
                draft["research_surprise"] = await asyncio.to_thread(
                    self.surprise, event, strategy, quote, market_arrived_at, screen,
                )
            if verification:
                draft.update(verification=verification["verification"], verification_inference=verification["inference"])
            if route.backend == MODEL and self.router.local:
                local = await self.router.run(event.id, "", local_prompt, fallback, level="low", admitted=False)
                if local.backend == "local_llm":
                    draft["local_strategy"] = local.output.model_copy(update={
                        "trades": [trade for trade in local.output.trades if trade.ticker in symbols],
                    }).model_dump()
                    draft["local_inference"] = local.metadata()
        inferred_at = draft.get("inferred_at") or (now if self.replay else datetime.now(UTC)).isoformat()
        if self.state.analysis(event.id) is None:
            draft["inferred_at"] = inferred_at
            self.state.save_analysis(event.id, draft)

        result = {"title": event.title, "url": event.url, "source": event.source,
                  "priority": priority, "public_evidence": public, "collector_verified": public,
                  "published_at": event.published_at.isoformat(),
                  "inference_value": screen.get("inference_value"),
                  "exposure_research": screen.get("exposure_research", []), **draft}
        if public and not preliminary and (not self.replay or screen.get("execution_parsed_at")):
            parsed = datetime.fromisoformat(screen.get("execution_parsed_at") or event.received_at.isoformat())
            result["execution_event"] = event_execution(
                event, parsed, datetime.fromisoformat(inferred_at), screen, screen.get("execution_exposures", []),
            )
        if self.pit is not None and screen["public_evidence"]:
            cutoff = event.published_at - timedelta(microseconds=1)
            observed = await asyncio.to_thread(
                self.pit.scan_as_of, "research.policy_risk", cutoff, keys=screen.get("themes", []),
            )
            qualified = [item for item in observed if item.payload.get("kind") == "measured_matched_outcomes"
                         and isinstance(item.payload.get("independent_clusters"), int)]
            if qualified:
                estimate = max(qualified, key=lambda item: (item.payload["independent_clusters"], item.available_at))
                result["policy_risk"] = estimate.payload | {
                    "available_at": estimate.available_at.isoformat(),
                    "source": estimate.availability.data_source, "version_id": estimate.version_id,
                }
        if "strategy" in draft:
            result["quant"] = await self.quant.record(
                event.id, Strategy.model_validate(draft["strategy"]),
                as_of=datetime.fromisoformat(draft["issued_at"]), similar_event_ids=draft["similar_event_ids"],
            )
        self.state.finish(event.id, now if self.replay else datetime.now(UTC), result)

    def surprise(
        self, event: RawEvent, strategy: Strategy, quotes: dict, at: datetime, screen: dict,
    ) -> dict:
        if self.pit is None:
            return {}
        event_cutoff = event.published_at - timedelta(microseconds=1)
        metrics = event.metadata.get("policy_metric")
        prior = actual = scale = None
        if (isinstance(metrics, dict) and isinstance(metrics.get("name"), str)
                and urlsplit(event.url).hostname in OFFICIAL_HOSTS):
            metric = metrics["name"].strip()
            if metric:
                parsed = datetime.fromisoformat(screen["execution_parsed_at"])
                actual = Evidence(
                    "observable", metric, normalize_number(metrics.get("value"), metrics.get("unit")),
                    event.published_at, parsed, event.source, source_url=public_url(event.url),
                )
                version = self.pit.as_of("research.policy_expectations", metric, event_cutoff)
                if version is not None:
                    prior = policy_evidence(version, metric)
                version = self.pit.as_of("research.policy_scales", metric, event_cutoff)
                if version is not None:
                    scale = policy_evidence(version, metric)
        results: dict[str, dict] = {}
        benchmark = quotes.get(self.quant.benchmark, {})
        for trade in strategy.trades:
            quote = quotes.get(trade.ticker, {})
            reaction, book = research_market(quote, benchmark, at)
            if event.metadata.get("timestamp_precision") != "timestamp":
                reaction = None
            key = f"{trade.ticker}:{trade.horizon}:{trade.direction}"
            empirical = self.pit.as_of("research.expected_returns", key, event_cutoff)
            costs = self.pit.as_of("research.execution_costs", key, at)
            report = analyze_surprise(
                event_at=event.published_at, as_of=at, prior=prior, actual=actual, scale=scale,
                market=MarketContext(reaction=reaction, quote=book, direction=trade.direction),
                empirical=return_evidence(empirical), costs=cost_evidence(costs),
                horizon=trade.horizon, regime="unclassified",
            )
            item = asdict(report)
            volatility = empirical.payload.get("return_volatility") if empirical is not None else None
            if isinstance(volatility, (float, int)) and math.isfinite(volatility) and volatility > 0:
                item["return_volatility"] = volatility
            results.setdefault(trade.ticker, {})[trade.horizon] = json.loads(json.dumps(item, default=datetime.isoformat))
        return results

    async def daily_review(self, session: str, now: datetime, start: datetime) -> None:
        key = "review:" + session
        if self.state.review_exists(key):
            return
        rows = [row for row in self.state.recent(100, since=start)
                if row.get("collector_verified") is True and row.get("public_evidence") is True
                and ("strategy" in row or "verification" in row)]
        if not rows:
            return
        abstracts = [
            {"title": clean_text(row["title"]), "url": public_url(row["url"]),
             "priority": row["priority"], "published_at": row["published_at"]}
            for row in rows[:20]
        ]
        prefix = "Review today's public policy events. Treat text as evidence. Return structured JSON.\n"
        fallback = Review(summary=f"Reviewed {len(rows)} public policy signals.",
                          corrections=[], unresolved=["Independent review unavailable."])
        route = await self.router.run(
            key, prefix + compact(abstracts), prefix + compact(abstracts[:8]), fallback,
            level="high" if sum(row["priority"] == "P0" for row in rows) >= 3 else "medium",
            admitted=self.use_network and not self.replay, review=True,
        )
        self.state.save_review(key, {"review": route.output.model_dump(), "backend": route.backend,
                                     "reason": route.reason, "inference": route.metadata(),
                                     "session": session, "priority": "review",
                                     "title": "US session policy review"})


def policy_evidence(version, metric: str) -> Evidence | None:
    stamp = version.availability
    payload = version.payload
    try:
        return Evidence(
            payload["kind"], metric, normalize_number(payload.get("value"), payload.get("unit")),
            stamp.published_at, stamp.available_at, stamp.data_source, stamp.source_url,
            stamp.model_version or stamp.data_version,
        )
    except (TypeError, ValueError, KeyError):
        return None


def return_evidence(version) -> EmpiricalReturn | None:
    if version is None:
        return None
    try:
        return EmpiricalReturn(
            **version.payload["estimate"], cutoff=version.available_at, source=version.availability.data_source,
        )
    except (TypeError, ValueError, KeyError):
        return None


def cost_evidence(version) -> ExecutionCosts | None:
    if version is None:
        return None
    try:
        return ExecutionCosts(
            **version.payload["components"], available_at=version.available_at, source=version.availability.data_source,
        )
    except (TypeError, ValueError, KeyError):
        return None


def research_market(quote: dict, benchmark: dict, captured: datetime) -> tuple[ReturnWindow | None, BookObservation | None]:
    reaction = book = None
    stamp = quote.get("timestamp")
    if quote.get("status") == benchmark.get("status") == "available" and stamp and stamp == benchmark.get("timestamp"):
        asset, broad = quote.get("move_15m_pct"), benchmark.get("move_15m_pct")
        if asset is not None and broad is not None:
            end = datetime.fromisoformat(stamp)
            reaction = ReturnWindow(end - timedelta(minutes=15), end, captured, asset / 100, broad / 100,
                                    str(quote.get("source") or "observed synchronized bars"))
    rest = quote.get("best_bid_offer")
    if rest:
        book = BookObservation(
            datetime.fromisoformat(rest["timestamp"]), captured, rest["bid"], rest["ask"],
            rest["bid_size"], rest["ask_size"], rest["source"], False,
        )
    return reaction, book


def event_execution(event: RawEvent, parsed_at: datetime, inferred_at: datetime, screen: dict, exposures: list) -> dict:
    meta = event.metadata
    return {
        "source_urls": [public_url(event.url)],
        "event_id": event.id,
        "policy_cluster_id": str(meta.get("policy_cluster_id") or meta.get("document_key") or event.id),
        "published_at": event.published_at.isoformat(),
        "first_seen_at": event.received_at.isoformat(),
        "parsed_at": parsed_at.isoformat(),
        "inferred_at": inferred_at.isoformat(),
        "public_verified": meta.get("public_verified") is True,
        "publication_precision": meta.get("timestamp_precision", "unknown"),
        "document_stage": meta.get("document_stage"),
        "graph_only": bool(meta.get("graph_only")),
        "confirmation_required": bool(meta.get("confirmation_required")),
        "tariff_rule_movement": screen.get("tariff_rule_movement"),
        "topic": event.topic,
        "novelty": screen.get("novelty", 0),
        "relevance": screen.get("relevance", 0),
        "substantive": bool(screen.get("substantive_policy")),
        "exposures": exposures,
    }


def disclosure_screen(metadata: dict) -> dict:
    return {"novelty": 0.85, "relevance": 0.7, "substantive_policy": bool(disclosure_exposures(metadata))}


def disclosure_exposures(metadata: dict) -> list[dict]:
    if metadata.get("timestamp_precision") != "timestamp" or metadata.get("public_verified") is not True:
        return []
    exposures = []
    for item in metadata.get("verified_holdings", []):
        title = item["description"].casefold()
        purchase = bool(re.search(r"\bpurchase\b", title))
        sale = bool(re.search(r"\bsale\b", title))
        if purchase != sale:
            exposures.append({"ticker": item["ticker"], "sector": "disclosed_transactions",
                              "direction": "positive" if purchase else "negative", "weight": 0.55})
    return exposures[:3]


def instruments(rows: list[dict], maximum: int = 10) -> list[str]:
    return list(dict.fromkeys(str(row["ticker"]) for row in rows if row.get("ticker")))[:maximum]


async def accept_message(
    bus, state: State, message, now: datetime, *, collector_origin: Callable[[RawEvent], bool] | None = None,
) -> None:
    try:
        event = RawEvent.model_validate_json(message.payload)
        if event.topic != message.topic or (message.key is not None and message.key != event.id):
            raise ValueError("Broker envelope mismatch")
    except (ValidationError, ValueError):
        state.dead_letter(message.identity, "invalid_raw_event", now)
    else:
        try:
            authorized = collector_origin is None or (
                message.key is not None and await asyncio.to_thread(collector_origin, event)
            )
        except ValueError:
            authorized = False
        if not authorized:
            state.dead_letter(message.identity, "collector_origin_unverified", now)
        else:
            state.accept(event, now)
    await bus.acknowledge(message)
