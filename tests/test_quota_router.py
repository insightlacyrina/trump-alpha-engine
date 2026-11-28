from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

from common.models import Verification
from llm_router.provider import ProviderRateLimit
from llm_router.quota import Limits, QuotaGate, quota_bucket, quota_day
from llm_router.router import Router


@pytest.fixture
async def redis():
    executable = shutil.which("redis-server")
    if not executable:
        pytest.fail("redis-server is required for the real Lua integration tests")
    with TemporaryDirectory(prefix="alpha-redis-", dir="/tmp") as temp:
        socket = str(Path(temp) / "r.sock")
        proc = await asyncio.create_subprocess_exec(
            executable, "--port", "0", "--unixsocket", socket, "--save", "", "--appendonly", "no",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        client = Redis(unix_socket_path=socket, socket_connect_timeout=0.2, socket_timeout=0.3)
        try:
            for _ in range(100):
                try:
                    if await client.ping():
                        break
                except RedisError:
                    await asyncio.sleep(0.02)
            else:
                pytest.fail(f"Redis did not become ready, process status {proc.returncode}")
            yield client
        finally:
            await client.aclose()
            if proc.returncode is None:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 5)


async def test_rolling_rpm_tpm_and_persistent_attempt_claim(redis):
    gate = QuotaGate(redis, "project", Limits(2, 900, 20))
    now = datetime(2026, 3, 9, 15, tzinfo=UTC)
    assert (await gate.reserve("first", 600, now)).decision == "ok"
    assert (await gate.reserve("large", 400, now)).decision == "tpm"
    assert (await gate.reserve("small", 300, now)).decision == "ok"
    assert (await gate.reserve("third", 1, now + timedelta(seconds=59))).decision == "rpm"
    assert (await gate.reserve("first", 1, now + timedelta(seconds=60))).decision == "already_attempted"
    accepted = await gate.reserve("third", 300, now + timedelta(seconds=60))
    assert (accepted.decision, accepted.rpm_remaining, accepted.tpm_remaining, accepted.rpd_remaining) == (
        "ok", 1, 600, 17,
    )


async def test_project_wide_atomicity_and_70_20_10_banks(redis):
    one = QuotaGate(redis, "same-project", Limits(100, 10_000, 10))
    two = QuotaGate(redis, "same-project", Limits(100, 10_000, 10))
    now = datetime(2026, 3, 9, 14, tzinfo=UTC)
    assert quota_bucket(now) == "market"
    results = await asyncio.gather(*[
        (one if i % 2 else two).reserve(str(i), 50, now) for i in range(30)
    ])
    assert sum(r.decision == "ok" for r in results) == 7
    after = now + timedelta(hours=10)
    results = [await two.reserve(f"after:{i}", 50, after) for i in range(3)]
    assert [r.decision for r in results] == ["ok", "ok", "reserved_daily_budget"]
    result = await one.reserve("review", 50, now + timedelta(hours=6), review=True)
    assert result.decision == "ok"
    assert result.buckets_used == {"market": 7, "after_hours": 2, "review": 1}
    assert result.rpd_remaining == 0


@pytest.mark.parametrize("before", [
    datetime(2026, 3, 8, 7, 59, 55, tzinfo=UTC),   # PST before the DST transition
    datetime(2026, 3, 9, 6, 59, 55, tzinfo=UTC),   # PDT after the DST transition
    datetime(2026, 11, 2, 7, 59, 55, tzinfo=UTC),  # PST after fall-back
])
async def test_pacific_midnight_resets_only_daily_budget(redis, before):
    gate = QuotaGate(redis, "project", Limits(10, 100, 10))
    assert (await gate.reserve("previous", 25, before)).rpd_remaining == 9
    after = before + timedelta(seconds=10)
    assert quota_day(before)[0] != quota_day(after)[0]
    status = await gate.status(after)
    assert status.rpd_remaining == 10
    assert status.tpm_remaining == 75
    assert status.rpm_remaining == 9


async def test_429_uses_local_once_without_cloud_retry(redis):
    gate = QuotaGate(redis, "project", Limits(20, 100_000, 10))
    counts = {"permit": 0, "cloud": 0, "local": 0}

    class FakeCloud:
        async def verify_free_project(self):
            counts["permit"] += 1

        async def generate(self, prompt, schema, level):
            counts["cloud"] += 1
            assert level == "low"
            raise ProviderRateLimit("provider_429")

    class FakeLocal:
        async def complete(self, prompt, schema):
            counts["local"] += 1
            assert prompt == "local evidence"
            return schema(summary="Local outcome", status="unverified", citations=[])

    base = Verification(summary="Rule fallback", status="unverified", citations=[])
    router = Router(gate, FakeCloud(), FakeLocal())
    result = await router.run("event", "public evidence", "local evidence", base, level="low", admitted=True)
    assert (result.backend, result.reason, result.output.summary) == ("local_llm", "provider_429", "Local outcome")
    result = await router.run("new-event", "public evidence", "local evidence", base, level="low", admitted=True)
    assert result.reason == "provider_cooldown"
    assert counts == {"permit": 2, "cloud": 1, "local": 2}
