"""Phase 7: race and security regressions (LLD #63/#64)."""
import asyncio
import uuid

from app.cache.redis import ValkeySessionCoordinator
from app.core.job_queue import JobQueueManager
from app.services.audio_validator import AudioFrameValidator


def test_concurrent_version_bumps_are_unique_and_monotonic():
    """50 overlapping reinterpretations must each get a distinct generation_version (no lost updates)."""
    sid = str(uuid.uuid4())

    async def run():
        return await asyncio.gather(*[ValkeySessionCoordinator.bump_question_version(sid, "q") for _ in range(50)])

    results = asyncio.run(run())
    gens = sorted(g for _, g in results)
    assert gens == list(range(1, 51))
    assert asyncio.run(ValkeySessionCoordinator.get_state(sid, "q")) == (50, 50)


def test_late_token_from_older_generation_is_detectably_stale():
    """A chunk carrying an older generation_version than the active one must be dropped by the stream guard."""
    sid = str(uuid.uuid4())

    async def run():
        _, old = await ValkeySessionCoordinator.bump_question_version(sid, "q")
        _, new = await ValkeySessionCoordinator.bump_question_version(sid, "q")
        _, active = await ValkeySessionCoordinator.get_state(sid, "q")
        return old, new, active

    old, new, active = asyncio.run(run())
    assert old != active and new == active


def test_ws_ticket_cannot_be_replayed_or_used_for_another_session():
    sid, other = str(uuid.uuid4()), str(uuid.uuid4())

    async def run():
        t1 = await ValkeySessionCoordinator.issue_ws_ticket(sid, user_id="u1")
        first = await ValkeySessionCoordinator.consume_ws_ticket(t1, expected_session_id=sid)
        replay = await ValkeySessionCoordinator.consume_ws_ticket(t1, expected_session_id=sid)
        t2 = await ValkeySessionCoordinator.issue_ws_ticket(sid, user_id="u1")
        cross = await ValkeySessionCoordinator.consume_ws_ticket(t2, expected_session_id=other)
        concurrent_ticket = await ValkeySessionCoordinator.issue_ws_ticket(sid, user_id="u1")
        racers = await asyncio.gather(*[ValkeySessionCoordinator.consume_ws_ticket(concurrent_ticket, expected_session_id=sid) for _ in range(10)])
        return first, replay, cross, racers

    first, replay, cross, racers = asyncio.run(run())
    assert first and first["user_id"] == "u1"
    assert replay is None
    assert cross is None
    assert sum(1 for r in racers if r) == 1  # exactly one concurrent handshake wins


def test_oversized_and_empty_audio_frames_are_rejected():
    v = AudioFrameValidator()
    assert not v.validate_frame(b"").valid
    assert not v.validate_frame(b"\x00" * (v.max_frame_bytes + 1)).valid
    assert v.validate_frame(b"\x00" * 3200).valid


def test_dead_lettered_job_is_kept_for_replay():
    async def run():
        q = JobQueueManager(num_workers=0)

        async def boom(payload):
            raise RuntimeError("secret payload text must not be stored")

        q.register_handler("x", boom)
        job_id = await q.enqueue("x", {"k": "v"}, max_retries=0)
        job = await q._queue.get()
        await q.process_single_job(job)
        assert job_id in q._failed_jobs and q._failed_jobs[job_id].error == "RuntimeError"
        assert await q.replay_failed_job(job_id) is True
    asyncio.run(run())
