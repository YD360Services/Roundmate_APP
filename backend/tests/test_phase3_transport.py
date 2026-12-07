"""Phase 3 live transport: per-user socket quota, ASR gap records, SIGTERM drain notice."""
import asyncio
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.api.websockets as ws_mod
import app.db.database as db_mod
from app.cache.redis import RedisCache
from app.db.database import Base
from app.db.models import TranscriptSegment


def test_user_ws_slots_are_capped_and_released():
    async def run():
        cache = RedisCache()  # no REDIS_URL -> in-process fallback
        uid = str(uuid.uuid4())
        assert await cache.acquire_user_ws_slot(uid, 2, 60)
        assert await cache.acquire_user_ws_slot(uid, 2, 60)
        assert not await cache.acquire_user_ws_slot(uid, 2, 60)
        await cache.release_user_ws_slot(uid)
        assert await cache.acquire_user_ws_slot(uid, 2, 60)
        other = str(uuid.uuid4())
        assert await cache.acquire_user_ws_slot(other, 2, 60)  # quotas are per user
    asyncio.run(run())


def test_asr_gap_is_persisted_without_invented_text(monkeypatch):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(db_mod, "SessionLocal", Session)
        gap_id = await ws_mod._persist_gap("00000000-0000-4000-8000-000000000031", {"user_id": "00000000-0000-4000-8000-000000000032"}, "asr_disconnected:ConnectionClosed")
        await ws_mod._close_gap(gap_id, started_at=0.0)
        async with Session() as db:
            seg = (await db.execute(select(TranscriptSegment).where(TranscriptSegment.session_id == "00000000-0000-4000-8000-000000000031"))).scalar_one()
        assert seg.is_gap and seg.raw_text == "" and seg.gap_reason.startswith("asr_disconnected")
        assert seg.duration_seconds and seg.duration_seconds > 0
        await engine.dispose()
    asyncio.run(run())


def test_drain_notice_reaches_live_queues_and_blocks_new_sockets(monkeypatch):
    async def run():
        q = ws_mod.PriorityOutboundQueue(maxsize=10)
        monkeypatch.setitem(ws_mod._outbound_queues, "sess-drain", q)
        monkeypatch.setattr(ws_mod, "_draining", False)
        notified = await ws_mod.notify_draining(timeout_s=0.01)
        assert notified >= 1
        msg = await q.get()
        assert msg["code"] == "SERVER_DRAINING" and msg["retryable"] is True
        assert ws_mod._draining is True

        closed = {}

        class FakeWS:
            async def close(self, code=1000, reason=""):
                closed["code"] = code

        await ws_mod.run_websocket_proxy(FakeWS(), str(uuid.uuid4()))
        assert closed["code"] == 1012
    asyncio.run(run())
    ws_mod._draining = False
