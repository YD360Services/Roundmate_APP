"""Valkey integration tests (LLD #62): the cache/queue code paths against a real Valkey server.

Runs only when VALKEY_TEST_URL is set (CI starts a disposable valkey service and sets it). The test
database is FLUSHED, so never point this at a shared or production instance.
"""
import asyncio
import json
import os
import time
import uuid

import pytest

VALKEY_URL = os.environ.get("VALKEY_TEST_URL")  # test-only switch, not app config
pytestmark = pytest.mark.skipif(not VALKEY_URL, reason="VALKEY_TEST_URL not set (CI-only integration tests)")


def _with_valkey(fn):
    """Run `fn()` with the global redis_cache bound to a fresh client on this event loop."""
    import redis.asyncio as aioredis
    from app.cache.redis import redis_cache

    async def run():
        client = aioredis.from_url(VALKEY_URL, decode_responses=True)
        await client.flushdb()
        prev = (redis_cache._client, redis_cache._redis_available)
        redis_cache._client, redis_cache._redis_available = client, True
        try:
            return await fn(client)
        finally:
            redis_cache._client, redis_cache._redis_available = prev
            await client.aclose()
    return asyncio.run(run())


def test_concurrent_version_bumps_are_atomic_and_unique():
    from app.cache.redis import ValkeySessionCoordinator
    sid = f"v-{uuid.uuid4()}"

    async def body(_client):
        return await asyncio.gather(*[ValkeySessionCoordinator.bump_question_version(sid) for _ in range(25)])
    results = _with_valkey(body)
    assert sorted(q for q, _ in results) == list(range(1, 26))


def test_idempotency_key_dedupes_across_managers():
    from app.core.job_queue import JobQueueManager

    async def body(client):
        a = await JobQueueManager().enqueue("session_summary", {"session_id": "s"}, idempotency_key="k1")
        b = await JobQueueManager().enqueue("session_summary", {"session_id": "s"}, idempotency_key="k1")
        return a, b, await client.llen("rm:arq:jobs")
    a, b, n = _with_valkey(body)
    assert a == b and n == 1


def test_reaper_requeues_orphaned_processing_job():
    from app.core.job_queue import JOBS_KEY, LEASE_KEY, LEASE_TIMEOUT_S, PROCESSING_KEY, JobQueueManager

    async def body(client):
        raw = json.dumps({"id": "orphan", "job_type": "session_summary", "payload": {}})
        await client.rpush(PROCESSING_KEY, raw)
        await client.hset(LEASE_KEY, "orphan", str(time.time() - LEASE_TIMEOUT_S - 5))
        n = await JobQueueManager().reap_stale_processing()
        return n, await client.lrange(JOBS_KEY, 0, -1), await client.llen(PROCESSING_KEY)
    n, jobs, processing = _with_valkey(body)
    assert n == 1 and len(jobs) == 1 and processing == 0


def test_ws_slot_limit_and_checkpoint_getdel():
    from app.cache.redis import redis_cache

    async def body(_client):
        uid = f"u-{uuid.uuid4()}"
        got = [await redis_cache.acquire_user_ws_slot(uid, 2, ttl_seconds=60) for _ in range(3)]
        await redis_cache.release_user_ws_slot(uid)
        again = await redis_cache.acquire_user_ws_slot(uid, 2, ttl_seconds=60)
        await redis_cache.set_cached_item("rm:drain_checkpoint:x", "{}", 60)
        first, second = await redis_cache.getdel("rm:drain_checkpoint:x"), await redis_cache.getdel("rm:drain_checkpoint:x")
        return got, again, first, second
    got, again, first, second = _with_valkey(body)
    assert got == [True, True, False] and again is True
    assert first == "{}" and second is None


def test_daily_answer_cap_is_shared_through_valkey():
    from app.services import plan_limits as pl

    async def body(_client):
        limits = pl.PlanLimits("p", daily_answers=1)
        return [await pl.consume_answer("u-cap", limits) for _ in range(2)]
    assert _with_valkey(body) == [True, False]


def test_counters_always_carry_a_ttl_and_windows_keep_their_first_expiry():
    from app.cache.redis import redis_cache

    async def body(client):
        await redis_cache._incr_by("rm:t:c", 5, ttl=100)
        ttl_c = await client.ttl("rm:t:c")
        await redis_cache.incr_window("rm:t:w", 100)
        await client.expire("rm:t:w", 50)              # pretend the window is half over
        await redis_cache.incr_window("rm:t:w", 100)   # must not extend the window
        ttl_w = await client.ttl("rm:t:w")
        pair = await redis_cache.incr_pair("rm:t:a", "rm:t:b", ttl=100)
        return ttl_c, ttl_w, pair, await client.ttl("rm:t:a")
    ttl_c, ttl_w, pair, ttl_a = _with_valkey(body)
    assert 0 < ttl_c <= 100 and 0 < ttl_w <= 50 and pair == (1, 1) and 0 < ttl_a <= 100


def test_corpus_bump_deletes_evidence_with_scan_and_wildcards_match_nothing():
    from app.cache.keys import K
    from app.cache.redis import redis_cache
    a, b = str(uuid.uuid4()), str(uuid.uuid4())

    async def body(client):
        for i in range(700):  # more than one SCAN/delete batch
            await redis_cache.set_versioned_evidence(a, f"fp{i}", ["c"], "v", "ctx")
        await redis_cache.set_versioned_evidence(b, "fp", ["c"], "v", "ctx")
        assert await redis_cache.purge_evidence("*") == 0          # a literal "*" tenant, not a wildcard
        await redis_cache.bump_corpus_version(a)
        left_a = [k async for k in client.scan_iter(match=K.evidence(a, "*"))]
        has_b = await client.exists(K.evidence(b, "fp"))
        await redis_cache.bump_corpus_version(None)
        has_b_after = await client.exists(K.evidence(b, "fp"))
        return left_a, has_b, has_b_after
    left_a, has_b, has_b_after = _with_valkey(body)
    assert left_a == [] and has_b == 1 and has_b_after == 0


def test_purge_sessions_removes_only_the_named_sessions():
    from app.cache.redis import redis_cache

    async def body(client):
        for k in ("rm:session:a:repeat:1", "rm:session:a:questions", "rm:session:ab:questions", "rm:other:a:x"):
            await client.set(k, "1")
        removed = await redis_cache.purge_sessions(["a"])
        return removed, sorted(await client.keys("*"))
    assert _with_valkey(body) == (2, ["rm:other:a:x", "rm:session:ab:questions"])
