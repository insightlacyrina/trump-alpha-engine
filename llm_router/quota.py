from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time, timedelta
from importlib.resources import files
from zoneinfo import ZoneInfo

from redis.asyncio import Redis

PACIFIC = ZoneInfo("America/Los_Angeles")
EASTERN = ZoneInfo("America/New_York")
BANKS = {"market": 70, "after_hours": 20, "review": 10}


@dataclass(frozen=True)
class Limits:
    rpm: int
    tpm: int
    rpd: int

    def __post_init__(self) -> None:
        if min(self.rpm, self.tpm, self.rpd) < 0:
            raise ValueError("Quota limits must be nonnegative")

    def allocations(self) -> dict[str, int]:
        allocations = {bank: self.rpd * weight // 100 for bank, weight in BANKS.items()}
        ranked = sorted(BANKS, key=lambda bank: -(self.rpd * BANKS[bank] % 100))
        for bank in ranked[: self.rpd - sum(allocations.values())]:
            allocations[bank] += 1
        return allocations


@dataclass(frozen=True)
class QuotaStatus:
    decision: str
    rpm_remaining: int
    tpm_remaining: int
    rpd_remaining: int
    bucket: str
    bucket_remaining: int
    reset_at: datetime
    cooldown_until: datetime | None
    buckets_used: dict[str, int]
    buckets_allocated: dict[str, int]

    def as_dict(self) -> dict:
        result = asdict(self)
        result["reset_at"] = self.reset_at.isoformat()
        if self.cooldown_until:
            result["cooldown_until"] = self.cooldown_until.isoformat()
        return result


def quota_day(now: datetime) -> tuple[str, datetime]:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Quota time must be timezone-aware")
    pacific = now.astimezone(PACIFIC)
    return pacific.date().isoformat(), datetime.combine(pacific.date() + timedelta(days=1), time(), PACIFIC)


def quota_bucket(now: datetime, review: bool = False) -> str:
    if review:
        return "review"
    eastern = now.astimezone(EASTERN)
    if eastern.weekday() < 5 and time(7) <= eastern.time() < time(16):
        return "market"
    return "after_hours"


class QuotaGate:
    def __init__(self, redis: Redis, project: str, limits: Limits) -> None:
        self.redis = redis
        self.limits = limits
        namespace = hashlib.sha256(project.encode()).hexdigest()[:20]
        self.prefix = f"alpha:quota:{{{namespace}}}:"
        self.script = redis.register_script(files("llm_router").joinpath("quota.lua").read_text())

    async def reserve(self, request: str, input_tokens: int, now: datetime, review: bool = False) -> QuotaStatus:
        if not request or input_tokens <= 0:
            raise ValueError("A request ID and positive token estimate are required")
        return await self._read(request, input_tokens, now, review, "reserve")

    async def status(self, now: datetime, review: bool = False) -> QuotaStatus:
        return await self._read("status", 0, now, review, "status")

    async def cooldown(self, seconds: int = 60) -> None:
        await self.redis.eval(
            'local t=redis.call("TIME"); local n=tonumber(t[1])*1000+math.floor(tonumber(t[2])/1000); '
            'local d=tonumber(ARGV[1]); local v=tonumber(redis.call("GET",KEYS[1])) or 0; '
            'if n+d>v then redis.call("PSETEX",KEYS[1],d,n+d) end; return 1',
            1, self.prefix + "cooldown", max(60, seconds) * 1000,
        )

    async def _read(self, request: str, cost: int, now: datetime, review: bool, action: str) -> QuotaStatus:
        day, reset = quota_day(now)
        bucket = quota_bucket(now, review)
        allocations = self.limits.allocations()
        ttl = int(reset.timestamp() - now.timestamp()) + 172800
        digest = hashlib.sha256(request.encode()).hexdigest()
        keys = [self.prefix + name for name in ("requests", "weights", "minute", f"day:{day}",
                                               "cooldown", f"request:{digest}")]
        result = await self.script(keys=keys, args=[
            int(now.timestamp() * 1000), cost, self.limits.rpm, self.limits.tpm, self.limits.rpd,
            bucket, allocations[bucket], digest, ttl, action,
        ])
        decision, rpm, tpm, rpd, remaining, blocked, *banks = result
        if isinstance(decision, bytes):
            decision = decision.decode()
        return QuotaStatus(
            decision, rpm, tpm, rpd, bucket, remaining, reset,
            datetime.fromtimestamp(blocked / 1000, UTC) if blocked else None,
            dict(zip(BANKS, banks, strict=True)), allocations,
        )
