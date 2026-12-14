"""Router stats survive restarts: saved to Valkey in the background, restored at startup, never on the answer path."""
import asyncio
import json

import pytest

from app.routing import stats as stats_mod
from app.routing.stats import MIN_SAMPLES, OUTCOME_WINDOW, TTFT_WINDOW, RouteStats


class FakeCache:
    def __init__(self):
        self.data = {}
        self.writes = 0

    async def get_cached_item(self, key):
        return self.data.get(key)

    async def set_cached_item(self, key, content, expire_seconds=0):
        self.writes += 1
        self.data[key] = content


@pytest.fixture
def cache(monkeypatch):
    from app.cache import redis as redis_mod
    fake = FakeCache()
    monkeypatch.setattr(redis_mod, "redis_cache", fake)
    monkeypatch.setattr(stats_mod, "_restore_attempted", False)
    return fake


def _warm(st, model, ms, n=MIN_SAMPLES, fails=0):
    for _ in range(n):
        st.record_ttft(model, ms)
        st.record_outcome(model, True)
    for _ in range(fails):
        st.record_outcome(model, False)


def test_export_import_round_trip_keeps_the_scores():
    a = RouteStats()
    _warm(a, "gemini", 500, fails=5)
    _warm(a, "groq", 300)
    b = RouteStats()
    assert b.import_state(json.loads(json.dumps(a.export_state()))) == 2
    for m in ("gemini", "groq"):
        assert b.get(m) == a.get(m)


def test_saved_numbers_count_as_older_than_live_ones():
    b = RouteStats()
    b.record_ttft("gemini", 9999)                                    # recorded after startup
    b.import_state({"gemini": {"ttft": [100] * TTFT_WINDOW, "ok": [0] * OUTCOME_WINDOW}})
    assert b.get("gemini").samples == TTFT_WINDOW                    # still bounded
    assert 9999 in list(b._ttft["gemini"])                           # the live sample is kept (newest end)
    assert list(b._ttft["gemini"])[-1] == 9999


def test_malformed_state_is_skipped():
    b = RouteStats()
    assert b.import_state("nope") == 0
    assert b.import_state({"": {"ttft": [1]}, "x": "bad", "y": {"ttft": ["abc"]}, "z": {"ttft": [-5], "ok": [1]}}) == 1
    assert b.get("z").samples == 0 and b.get("z").outcomes == 1


def test_restart_restores_scores(cache):
    before = RouteStats()
    _warm(before, "gemini", 400, fails=10)

    async def run():
        await stats_mod.load(before)            # nothing saved yet
        assert await stats_mod.save(before)
        after = RouteStats()                    # the new process
        assert await stats_mod.load(after) == 1
        return after

    after = asyncio.run(run())
    assert after.get("gemini") == before.get("gemini")
    raw = cache.data[stats_mod.PERSIST_KEY]
    assert "gemini" in raw and len(raw) < 5000                       # numbers and model ids only


def test_no_save_before_restore_so_a_quick_shutdown_cannot_wipe_saved_stats(cache):
    cache.data[stats_mod.PERSIST_KEY] = json.dumps({"gemini": {"ttft": [400] * MIN_SAMPLES, "ok": [1] * 5}})

    async def run():
        return await stats_mod.save(RouteStats())

    assert asyncio.run(run()) is False
    assert "gemini" in cache.data[stats_mod.PERSIST_KEY]


def test_persist_loop_saves_only_when_something_changed(cache):
    st = RouteStats()

    async def run():
        task = asyncio.create_task(stats_mod.persist_loop(interval_s=0.01, stats=st))
        await asyncio.sleep(0.05)
        idle_writes = cache.writes
        st.record_ttft("groq", 250)
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return idle_writes

    idle_writes = asyncio.run(run())
    assert idle_writes == 0 and cache.writes == 1
    assert "groq" in cache.data[stats_mod.PERSIST_KEY]


def test_cache_failure_never_raises(monkeypatch):
    from app.cache import redis as redis_mod

    class Broken:
        async def get_cached_item(self, key):
            raise ConnectionError("down")

        async def set_cached_item(self, key, content, expire_seconds=0):
            raise ConnectionError("down")

    monkeypatch.setattr(redis_mod, "redis_cache", Broken())

    async def run():
        return await stats_mod.load(RouteStats()), await stats_mod.save(RouteStats())

    assert asyncio.run(run()) == (0, False)
