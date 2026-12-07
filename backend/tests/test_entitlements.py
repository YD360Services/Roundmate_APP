"""Server-side entitlements (option A): ledger, live-session metering, PayU confirm, admin grants."""
import asyncio
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.database import Base
import app.db.models  # noqa: F401  (register every table before create_all)
from app.db.models import TokenLedger, User
from app.services import entitlements as ent


@pytest.fixture
def db(tmp_path, monkeypatch):
    import app.db.database as dbm
    path = str(tmp_path / "ent.db").replace("\\", "/")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(dbm, "SessionLocal", Session)
    monkeypatch.setattr(settings, "INITIAL_ADMIN_EMAILS", "")
    monkeypatch.setattr(settings, "LIVE_TOKEN_BLOCK_MINUTES", 30)
    monkeypatch.setattr(settings, "LIVE_TOKEN_BLOCK_COST", 0.5)
    yield Session
    asyncio.run(engine.dispose())


def _user(Session, tokens=0.0, email=None, **extra):
    async def run():
        async with Session() as s:
            u = User(email=email or f"{uuid.uuid4().hex[:8]}@example.test", password_hash="x",
                     tokens_balance=tokens, tokens_used=0.0, **extra)
            s.add(u)
            await s.commit()
            return str(u.id)
    return asyncio.run(run())


def _balance(Session, uid):
    async def run():
        async with Session() as s:
            return float((await s.get(User, uuid.UUID(uid))).tokens_balance)
    return asyncio.run(run())


def _ledger(Session, **where):
    async def run():
        async with Session() as s:
            q = select(func.count(TokenLedger.id))
            for k, v in where.items():
                q = q.where(getattr(TokenLedger, k) == v)
            return (await s.execute(q)).scalar()
    return asyncio.run(run())


def _charge(Session, uid, sid, block):
    async def run():
        async with Session() as s:
            return await ent.charge_live_block(s, uid, sid, block)
    return asyncio.run(run())


# ── catalogue ──────────────────────────────────────────────────────────────────────────────────
def test_plan_totals_and_productinfo_match_the_frontend_catalogue():
    assert ent.plan_total_inr("token_1") == 353.0          # 299 + 18% GST (54)
    assert ent.plan_total_inr("weekly") == 1297.0          # 1099 + 198
    assert ent.plan_total_inr("nope") is None
    assert ent.plan_id_for_productinfo("1SessionToken") == "token_1"
    assert ent.plan_id_for_productinfo("Weekly Pass") == "weekly"
    assert ent.plan_id_for_productinfo("Something else") is None


# ── charging ───────────────────────────────────────────────────────────────────────────────────
def test_each_block_is_charged_exactly_once(db):
    uid = _user(db, tokens=1.0)
    first = _charge(db, uid, "00000000-0000-4000-8000-000000000001", 0)
    again = _charge(db, uid, "00000000-0000-4000-8000-000000000001", 0)       # reconnect / second worker
    assert first.reason == "charged" and first.balance == 0.5
    assert again.ok and again.reason == "already_paid"
    assert _balance(db, uid) == 0.5
    assert _charge(db, uid, "00000000-0000-4000-8000-000000000001", 1).reason == "charged"
    assert _balance(db, uid) == 0.0
    assert _ledger(db, session_id="00000000-0000-4000-8000-000000000001", kind="charge") == 2


def test_insufficient_balance_is_refused_and_never_goes_negative(db):
    uid = _user(db, tokens=0.25)
    res = _charge(db, uid, "00000000-0000-4000-8000-000000000002", 0)
    assert not res.ok and res.reason == "insufficient_tokens"
    assert _balance(db, uid) == 0.25 and _ledger(db, session_id="00000000-0000-4000-8000-000000000002") == 0


def test_active_subscription_and_admins_are_not_charged(db, monkeypatch):
    sub = _user(db, tokens=0.0, subscription_plan="monthly",
                subscription_expires_at=datetime.utcnow() + timedelta(days=3))
    assert _charge(db, sub, "00000000-0000-4000-8000-000000000003", 0).reason == "unlimited"
    expired = _user(db, tokens=0.0, subscription_plan="monthly",
                    subscription_expires_at=datetime.utcnow() - timedelta(days=1))
    assert _charge(db, expired, "00000000-0000-4000-8000-000000000004", 0).reason == "insufficient_tokens"
    monkeypatch.setattr(settings, "INITIAL_ADMIN_EMAILS", "boss@example.test")
    admin = _user(db, tokens=0.0, email="boss@example.test")
    assert _charge(db, admin, "00000000-0000-4000-8000-000000000005", 0).reason == "unlimited"
    assert _ledger(db, kind="charge") == 0


# ── crediting ──────────────────────────────────────────────────────────────────────────────────
def test_purchase_is_credited_once_per_reference_and_subscriptions_extend(db):
    uid = _user(db, tokens=0.0)

    async def run():
        async with db() as s:
            u = await s.get(User, uuid.UUID(uid))
            a = await ent.credit_plan_purchase(s, u, "token_2", external_ref="payu:T1")
            b = await ent.credit_plan_purchase(s, u, "token_2", external_ref="payu:T1")
            await ent.credit_plan_purchase(s, u, "weekly", external_ref="payu:T2")
            first_exp = u.subscription_expires_at
            await ent.credit_plan_purchase(s, u, "weekly", external_ref="payu:T3")
            return a, b, float(u.tokens_balance), first_exp, u.subscription_expires_at
    a, b, bal, first_exp, second_exp = asyncio.run(run())
    assert a is True and b is False and bal == 2.0
    assert (second_exp - first_exp).days == 7          # stacked on the unexpired pass, not reset to now


# ── PayU confirm endpoint ──────────────────────────────────────────────────────────────────────
def _confirm(db, monkeypatch, uid, tx, txnid="TXN123"):
    from app.api import billing

    async def fake_verify(_txnid):
        return tx
    monkeypatch.setattr(billing, "_payu_verify", fake_verify)

    async def run():
        async with db() as s:
            u = await s.get(User, uuid.UUID(uid))
            return await billing.confirm_payu_purchase(billing.PayUConfirm(txnid=txnid), current_user=u, db=s)
    return asyncio.run(run())


def test_payu_confirm_credits_a_verified_payment_once(db, monkeypatch):
    uid = _user(db, email="buyer@example.test")
    tx = {"status": "success", "email": "Buyer@Example.test", "productinfo": "1SessionToken", "amt": "353.00"}
    first = _confirm(db, monkeypatch, uid, tx)
    second = _confirm(db, monkeypatch, uid, tx)
    assert first["credited"] is True and first["tokens_balance"] == 1.0
    assert second["credited"] is False and second["tokens_balance"] == 1.0


@pytest.mark.parametrize("tx,code", [
    ({"status": "failure", "email": "buyer@example.test", "productinfo": "1SessionToken", "amt": "353"}, 402),
    ({"status": "success", "email": "other@example.test", "productinfo": "1SessionToken", "amt": "353"}, 403),
    ({"status": "success", "email": "buyer@example.test", "productinfo": "1SessionToken", "amt": "1"}, 409),
    ({"status": "success", "email": "buyer@example.test", "productinfo": "Mystery", "amt": "353"}, 409),
])
def test_payu_confirm_rejects_unpaid_foreign_or_mismatched_payments(db, monkeypatch, tx, code):
    uid = _user(db, email="buyer@example.test")
    with pytest.raises(HTTPException) as e:
        _confirm(db, monkeypatch, uid, tx)
    assert e.value.status_code == code and _balance(db, uid) == 0.0


def test_payu_confirm_rejects_malformed_txnid_and_unconfigured_server(db, monkeypatch):
    from app.api import billing
    real_verify = billing._payu_verify
    uid = _user(db, email="buyer@example.test")
    with pytest.raises(HTTPException) as e:
        _confirm(db, monkeypatch, uid, {}, txnid="bad id;drop")
    assert e.value.status_code == 400
    monkeypatch.setattr(settings, "PAYU_KEY", "")
    with pytest.raises(HTTPException) as e:
        asyncio.run(real_verify("TXN1"))
    assert e.value.status_code == 503


# ── live-session meter ─────────────────────────────────────────────────────────────────────────
def _open_meter(uid, sid):
    from app.api.websockets import LiveSessionMeter
    m = LiveSessionMeter(uid, sid)
    return m, asyncio.run(m.open())


def test_meter_refuses_an_empty_balance_and_charges_block_zero_once(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    broke = _user(db, tokens=0.0)
    _, ok = _open_meter(broke, str(uuid.uuid4()))
    assert ok is False
    rich = _user(db, tokens=2.0)
    sid = str(uuid.uuid4())
    _, ok1 = _open_meter(rich, sid)
    _, ok2 = _open_meter(rich, sid)        # reconnect inside the same paid half hour
    assert ok1 and ok2 and _balance(db, rich) == 1.5


def test_meter_fails_open_when_billing_is_down(db, monkeypatch):
    from app.services import entitlements
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")

    async def boom(*_a, **_k):
        raise RuntimeError("db down")
    monkeypatch.setattr(entitlements, "paid_blocks", boom)
    _, ok = _open_meter(_user(db, tokens=0.0), str(uuid.uuid4()))
    assert ok is True


def test_meter_closes_the_socket_with_4402_when_tokens_run_out(db, monkeypatch):
    from app.api.websockets import LiveSessionMeter
    from app.cache.redis import redis_cache
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    monkeypatch.setattr(LiveSessionMeter, "TICK_S", 0)
    uid = _user(db, tokens=0.5)
    sid = str(uuid.uuid4())

    class WS:
        sent, closed = [], None

        async def send_json(self, m):
            self.sent.append(m)

        async def close(self, code=1000, reason=""):
            WS.closed = code

    async def run():
        m = LiveSessionMeter(uid, sid)
        assert await m.open()                                     # block 0 paid, balance now 0
        await redis_cache._incr_by(m.key, ent.block_due_at(1), ttl=60)   # 31 minutes have passed
        ws = WS()
        await asyncio.wait_for(m.run(ws), 5)
        return ws
    ws = asyncio.run(run())
    assert WS.closed == 4402 and ws.sent[-1]["code"] == "TOKENS_EXHAUSTED"


def test_shadow_mode_meters_but_never_closes(db, monkeypatch):
    from app.api.websockets import LiveSessionMeter
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "shadow")
    m, ok = _open_meter(_user(db, tokens=0.0), str(uuid.uuid4()))
    assert ok is False and m.paid == 1           # counted as unpaid, so the next try is the next block
    assert ent.mode() == "shadow"
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "bogus")
    assert ent.mode() == "shadow"                # unknown values never mean enforce


# ── admin grants (moving existing balances onto the server) ────────────────────────────────────
def test_admin_grant_adds_and_removes_tokens_without_going_negative(db):
    from app.api.admins import TokenGrantBody, grant_user_tokens
    uid = _user(db, tokens=0.0, email="cand@example.test")

    async def grant(who, tokens):
        async with db() as s:
            admin = User(id=uuid.uuid4(), email="admin@example.test", password_hash="x")
            return await grant_user_tokens(who, TokenGrantBody(tokens=tokens, reason="migrate"), admin=admin, db=s)
    assert asyncio.run(grant(uid, 2.5))["tokens_balance"] == 2.5
    assert asyncio.run(grant("cand@example.test", -10))["tokens_balance"] == 0.0   # by email; clamps at 0

    async def amounts():
        async with db() as s:
            return sorted(r for (r,) in (await s.execute(select(TokenLedger.amount))).all())
    assert asyncio.run(amounts()) == [-2.5, 2.5]       # ledger shows what really changed
    with pytest.raises(HTTPException) as e:
        asyncio.run(grant(uid, 5000))
    assert e.value.status_code == 422


# ── 1-minute grace past each half hour ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("minutes,seconds,tokens", [
    (0, 0, 0.5), (30, 0, 0.5), (30, 59, 0.5), (31, 0, 1.0),
    (45, 0, 1.0), (60, 0, 1.0), (60, 59, 1.0), (61, 0, 1.5), (91, 0, 2.0),
])
def test_next_block_waits_one_minute_past_the_half_hour(monkeypatch, minutes, seconds, tokens):
    monkeypatch.setattr(settings, "LIVE_TOKEN_BLOCK_MINUTES", 30)
    monkeypatch.setattr(settings, "LIVE_TOKEN_BLOCK_COST", 0.5)
    monkeypatch.setattr(settings, "LIVE_TOKEN_GRACE_SECONDS", 60)
    assert ent.tokens_for_duration(minutes * 60 + seconds) == tokens


def test_meter_does_not_charge_inside_the_grace_minute(db, monkeypatch):
    from app.api.websockets import LiveSessionMeter
    from app.cache.redis import redis_cache
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    monkeypatch.setattr(settings, "LIVE_TOKEN_GRACE_SECONDS", 60)
    uid = _user(db, tokens=2.0)
    sid = str(uuid.uuid4())
    key = f"rm:session:{sid}:metered_s"

    async def open_after(extra_seconds):
        if extra_seconds:
            await redis_cache._incr_by(key, extra_seconds, ttl=60)
        return await LiveSessionMeter(uid, sid).open()

    assert asyncio.run(open_after(0)) and _balance(db, uid) == 1.5                       # 0:00 -> 0.5
    assert asyncio.run(open_after(ent.block_seconds() + 30)) and _balance(db, uid) == 1.5  # 30:30, in grace
    assert asyncio.run(open_after(30)) and _balance(db, uid) == 1.0                      # 31:00 -> 1.0
    assert _ledger(db, session_id=sid, kind="charge") == 2
