from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from app.evidence import find_evidence
from app.state import State
from common.models import RawEvent, Review, Strategy, Verification
from llm_router.context import (
    clean_text,
    cloud_public,
    compact,
    public_url,
    strategy_prompts,
    verification_prompts,
)
from llm_router.quota import EASTERN
from llm_router.router import Router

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
    from llm_router.context import OFFICIAL_HOSTS

    return (hit.get("public_verified") is True
            and urlsplit(str(hit.get("url", ""))).hostname in OFFICIAL_HOSTS | approved_hosts)


class Pipeline:
    def __init__(
        self, *, state: State, parser, funnel, graph, vector, quant, router: Router,
        client: httpx.AsyncClient, batch_seconds: int, cloud_fraction: int, trusted_hosts: set[str],
        use_bge: bool, use_network: bool = True, replay: bool = False,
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
        event = await self.parser.parse(event)
        if not self.replay:
            now = datetime.now(UTC)
        meta = event.metadata
        if meta.get("graph_only"):
            await asyncio.to_thread(
                self.graph.record_oge, event.id, event.url, event.published_at, event.text,
                int(meta.get("legal_lag_min", 30)), int(meta.get("legal_lag_max", 45)),
                meta.get("verified_holdings"),
            )
            self.state.finish(event.id, now, {"kind": "graph_only", "title": event.title})
            return
        disposition = await self.funnel.assess(event)
        screened = disposition.signal
        if meta.get("timestamp_precision") == "date":
            fresh = self.replay or now.astimezone(EASTERN).date() == event.published_at.astimezone(EASTERN).date()
        else:
            fresh = self.replay or timedelta(minutes=-5) <= now - event.published_at <= timedelta(hours=6)
        if screened is None:
            self.state.finish(event.id, now, {"kind": disposition.reason, "title": event.title}, countable=fresh and not disposition.duplicate)
            return
        data = screened.model_dump(mode="json")
        themes = self.graph.themes_for(event.title + "\n" + event.text)
        data["themes"] = sorted(set(data["themes"]) | set(themes))
        dense = await self.dense(event.title + "\n" + event.text[:9000])
        public = cloud_public(event, self.trusted_hosts)
        if public:
            await asyncio.to_thread(
                self.vector.upsert, event.id, event.title + "\n" + event.text[:9000], dense,
                {"title": event.title, "url": event.url, "occurred_at": event.published_at,
                 "public_verified": True, "document_stage": meta.get("document_stage")},
            )
        else:
            # Private and unsupported records stay in the local workflow and never join cloud-retrieved history.
            await asyncio.to_thread(
                self.vector.upsert, event.id, event.title + "\n" + event.text[:9000], dense,
                {"title": event.title, "occurred_at": event.published_at, "public_verified": False},
            )
        rows = await asyncio.to_thread(self.graph.two_hop, data["themes"])
        if (event.topic == "raw.policy" and data["substantive_policy"] and public
                and meta.get("timestamp_precision") == "timestamp"):
            research = instruments(rows, maximum=5)
            if research:
                await self.quant.schedule_event_study(event.id, research, event.published_at, tags=data["themes"])
        if not fresh or data["priority"] == "P2":
            self.state.finish(event.id, now, {"kind": "indexed", "title": event.title,
                                              "priority": data["priority"]}, countable=fresh)
            return
        data["public_evidence"] = public
        self.state.screen(event, data, now, self.batch_seconds, public)

    async def analyze(self, row, now: datetime) -> None:
        event = RawEvent.model_validate_json(row["parsed"])
        screen = json.loads(row["screen"])
        priority = screen["priority"]

        async def recall() -> list[dict]:
            text = event.title + "\n" + event.text[:9000]
            dense = await self.dense(text)
            results = await asyncio.to_thread(self.vector.search, text, dense, 15,
                                                as_of=event.published_at, exclude_event_id=event.id, public_only=True)
            return [hit for hit in results if public_history(hit, self.trusted_hosts)][:3]

        async def graph_and_snapshot() -> tuple[list[dict], list[str], dict]:
            graph = await asyncio.to_thread(self.graph.two_hop, screen["themes"])
            symbols = instruments(graph)
            quote = await self.quant.market_context(symbols, as_of=now) if symbols else {}
            return graph, symbols, quote

        draft = self.state.analysis(event.id)
        if draft is None and priority == "P1":
            hits = await recall()
            evidence = await find_evidence(
                event, self.client, hits, now, use_network=self.use_network and screen["public_evidence"],
            )
            prompt, local_prompt = verification_prompts(event, evidence)
            fallback = Verification(summary="Available official evidence did not establish this claim.",
                                    status="unverified", citations=[])
            route = await self.router.run(event.id, prompt, local_prompt, fallback, level="low",
                                          admitted=bool(row["admitted"]))
            citations = {source["url"] for source in evidence}
            verified = route.output
            if verified.status != "unverified" and not verified.citations or any(url not in citations for url in verified.citations):
                verified = fallback
            draft = {"verification": verified.model_dump(), "backend": route.backend, "reason": route.reason}
        elif draft is None:
            hits, (graph, symbols, quote) = await asyncio.gather(recall(), graph_and_snapshot())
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
                                          admitted=bool(row["admitted"]))
            strategy = route.output.model_copy(update={
                "trades": [trade for trade in route.output.trades if trade.ticker in symbols],
            })
            draft = {
                "strategy": strategy.model_dump(), "backend": route.backend, "reason": route.reason,
                "context_token_estimate": tokens, "similar_event_ids": hit_ids,
                "issued_at": (now if self.replay else datetime.now(UTC)).isoformat(),
            }
        if self.state.analysis(event.id) is None:
            self.state.save_analysis(event.id, draft)

        result = {"title": event.title, "url": event.url, "source": event.source,
                  "priority": priority, "public_evidence": screen["public_evidence"],
                  "published_at": event.published_at.isoformat(), **draft}
        if "strategy" in draft:
            result["quant"] = await self.quant.record(
                event.id, Strategy.model_validate(draft["strategy"]),
                as_of=datetime.fromisoformat(draft["issued_at"]), similar_event_ids=draft["similar_event_ids"],
            )
        self.state.finish(event.id, now if self.replay else datetime.now(UTC), result)

    async def daily_review(self, session: str, now: datetime, start: datetime) -> None:
        key = "review:" + session
        if self.state.review_exists(key):
            return
        rows = [row for row in self.state.recent(100, since=start)
                if row.get("public_evidence") and ("strategy" in row or "verification" in row)]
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
            admitted=True, review=True,
        )
        self.state.save_review(key, {"review": route.output.model_dump(), "backend": route.backend,
                                     "reason": route.reason, "session": session, "priority": "review",
                                     "title": "US session policy review"})


def instruments(rows: list[dict], maximum: int = 10) -> list[str]:
    return list(dict.fromkeys(str(row["ticker"]) for row in rows if row.get("ticker")))[:maximum]


async def accept_message(bus, state: State, message, now: datetime) -> None:
    try:
        event = RawEvent.model_validate_json(message.payload)
        if event.topic != message.topic:
            raise ValueError("Topic and payload mismatch")
    except (ValidationError, ValueError):
        state.dead_letter(message.identity, "invalid_raw_event", now)
    else:
        state.accept(event, now)
    await bus.acknowledge(message)
