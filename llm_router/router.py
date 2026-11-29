from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Generic, Protocol, TypeVar

from pydantic import BaseModel, ValidationError
from redis.exceptions import RedisError

from common.local import LocalUnavailable
from llm_router.provider import MODEL, CloudUnavailable, Provider, ProviderRateLimit, ThinkingLevel
from llm_router.quota import QuotaGate

LOGGER = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class Local(Protocol):
    async def complete(self, prompt: str, schema: type[T]) -> T: ...


@dataclass(frozen=True)
class RoutingResult(Generic[T]):
    output: T
    backend: str
    reason: str
    thinking_level: ThinkingLevel
    elapsed_ms: int = 0
    reserved_input_tokens: int | None = None
    usage: dict | None = None
    model_version: str | None = None

    def metadata(self) -> dict:
        return {
            "backend": self.backend, "reason": self.reason, "level": self.thinking_level,
            "elapsed_ms": self.elapsed_ms, "reserved_input_tokens": self.reserved_input_tokens,
            "usage": self.usage, "model_version": self.model_version,
        }


class Router:
    def __init__(self, gate: QuotaGate, provider: Provider | None, local: Local | None,
                 claim_attempt: Callable[[str], bool] | None = None) -> None:
        self.gate = gate
        self.provider = provider
        self.local = local
        self.claim_attempt = claim_attempt

    async def run(
        self, request_id: str, prompt: str, local_prompt: str, fallback: T, *,
        level: ThinkingLevel, admitted: bool, review: bool = False,
    ) -> RoutingResult[T]:
        start = monotonic()
        reserved = None
        schema = type(fallback)
        reason = "cloud_disabled" if admitted else "local_funnel"
        if admitted and self.provider:
            try:
                await self.provider.verify_free_project()
                # UTF-8 bytes are a conservative reservation for subword tokenization.
                # Include the schema and a margin for provider framing.
                estimated_input = len(prompt.encode()) + len(json.dumps(schema.model_json_schema()).encode()) + 1024
                quota = await self.gate.reserve(request_id, estimated_input, datetime.now(UTC), review)
                reason = quota.decision
                if reason == "ok":
                    if self.claim_attempt and not self.claim_attempt(request_id):
                        reason = "already_attempted"
                    else:
                        reserved = estimated_input
                        output = await self.provider.generate(prompt, schema, level)
                        result_usage = getattr(self.provider, "usage", None)
                        usage = result_usage.get() if result_usage is not None else None
                        return RoutingResult(output, MODEL, "", level, round(1000 * (monotonic() - start)), reserved,
                                             usage, (usage or {}).get("model_version") or MODEL)
            except ProviderRateLimit:
                reason = "provider_429"
                try:
                    await self.gate.cooldown()
                except RedisError as exc:
                    LOGGER.warning("Quota cooldown could not be persisted (%s)", type(exc).__name__)
            except CloudUnavailable as exc:
                reason = str(exc)
            except (RedisError, ValidationError, OSError, TimeoutError) as exc:
                reason = f"cloud_{type(exc).__name__.lower()}"
        if self.local:
            try:
                output = await self.local.complete(local_prompt, schema)
                model = getattr(getattr(self.local, "model", None), "name", None)
                return RoutingResult(output, "local_llm", reason, level, round(1000 * (monotonic() - start)),
                                     reserved, model_version=model)
            except (LocalUnavailable, ValidationError, OSError, TimeoutError):
                pass
        return RoutingResult(fallback, "local_rules", reason, level, round(1000 * (monotonic() - start)),
                             reserved, model_version="rules-v2")
