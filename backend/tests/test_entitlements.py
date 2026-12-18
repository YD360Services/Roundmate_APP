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
def _confirm(db, monkeypatch, uid, tx, txnid="TXN123", background=None):
    from fastapi import BackgroundTasks
    from app.api import billing
    background = background if background is not None else BackgroundTasks()

    async def fake_verify(_txnid):
        return tx
    monkeypatch.setattr(billing, "_payu_verify", fake_verify)

    async def run():
        async with db() as s:
            u = await s.get(User, uuid.UUID(uid))
            return await billing.confirm_payu_purchase(billing.PayUConfirm(txnid=txnid), background,
                                                       current_user=u, db=s)
    return asyncio.run(run())


def test_payu_confirm_credits_a_verified_payment_once(db, monkeypatch):
    uid = _user(db, email="buyer@example.test")
    tx = {"status": "success", "email": "Buyer@Example.test", "productinfo": "1SessionToken", "amt": "353.00"}
    from fastapi import BackgroundTasks
    bg1, bg2 = BackgroundTasks(), BackgroundTasks()
    first = _confirm(db, monkeypatch, uid, tx, background=bg1)
    second = _confirm(db, monkeypatch, uid, tx, background=bg2)
    assert first["credited"] is True and first["tokens_balance"] == 1.0
    assert second["credited"] is False and second["tokens_balance"] == 1.0
    # One receipt, for the first credit only (a refresh or retry of the same txnid sends nothing).
    assert len(bg1.tasks) == 1 and len(bg2.tasks) == 0
    assert bg1.tasks[0].kwargs["txnid"] == "TXN123" and bg1.tasks[0].kwargs["plan_id"] == "token_1"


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


# ── live-session meter (session time, not audio) ──────────────────────────────────────────────
def _session(Session, uid, *, started_ago_s=0, ended_after_s=None):
    """A live session row that started `started_ago_s` seconds ago (and ended `ended_after_s` after it started)."""
    async def run():
        from app.db.models import Session as LiveSession
        start = datetime.utcnow() - timedelta(seconds=started_ago_s)
        async with Session() as s:
            row = LiveSession(user_id=uuid.UUID(uid), session_name="t", company_name="c", role_name="r",
                              started_at=start, status="ended" if ended_after_s is not None else "active",
                              ended_at=start + timedelta(seconds=ended_after_s) if ended_after_s is not None else None)
            s.add(row)
            await s.commit()
            return str(row.id)
    return asyncio.run(run())


def _backdate(Session, sid, started_ago_s):
    async def run():
        from app.db.models import Session as LiveSession
        async with Session() as s:
            row = await s.get(LiveSession, uuid.UUID(sid))
            row.started_at = datetime.utcnow() - timedelta(seconds=started_ago_s)
            await s.commit()
    asyncio.run(run())


def _settle(Session, uid, sid):
    async def run():
        async with Session() as s:
            return await ent.settle_session(s, uid, sid)
    return asyncio.run(run())


def _open_meter(uid, sid):
    from app.api.websockets import LiveSessionMeter
    m = LiveSessionMeter(uid, sid)
    return m, asyncio.run(m.open())


def test_meter_refuses_an_empty_balance_and_charges_block_zero_once(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    broke = _user(db, tokens=0.0)
    _, ok = _open_meter(broke, _session(db, broke))
    assert ok is False
    rich = _user(db, tokens=2.0)
    sid = _session(db, rich)
    _, ok1 = _open_meter(rich, sid)
    _, ok2 = _open_meter(rich, sid)        # reconnect inside the same paid half hour
    assert ok1 and ok2 and _balance(db, rich) == 1.5


def test_meter_fails_open_when_billing_is_down(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")

    async def boom(*_a, **_k):
        raise RuntimeError("db down")
    monkeypatch.setattr(ent, "paid_blocks", boom)
    uid = _user(db, tokens=0.0)
    _, ok = _open_meter(uid, _session(db, uid))
    assert ok is True


def test_meter_closes_the_socket_with_4402_when_tokens_run_out(db, monkeypatch):
    from app.api.websockets import LiveSessionMeter
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    monkeypatch.setattr(LiveSessionMeter, "TICK_S", 0)
    uid = _user(db, tokens=0.5)
    sid = _session(db, uid)

    class WS:
        sent, closed = [], None

        async def send_json(self, m):
            self.sent.append(m)

        async def close(self, code=1000, reason=""):
            WS.closed = code

    async def opened():
        return await LiveSessionMeter(uid, sid).open()
    assert asyncio.run(opened())                                 # block 0 paid, balance now 0
    _backdate(db, sid, ent.block_due_at(1))                      # the session has now run 30:59

    async def run():
        ws = WS()
        await asyncio.wait_for(LiveSessionMeter(uid, sid).run(ws), 5)
        return ws
    ws = asyncio.run(run())
    assert WS.closed == 4402 and ws.sent[-1]["code"] == "TOKENS_EXHAUSTED"


def test_shadow_mode_meters_but_never_closes(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "shadow")
    uid = _user(db, tokens=0.0)
    _, ok = _open_meter(uid, _session(db, uid))
    assert ok is False                           # the caller only refuses in enforce
    assert ent.mode() == "shadow"
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "bogus")
    assert ent.mode() == "shadow"                # unknown values never mean enforce


def test_session_time_is_charged_without_any_audio(db, monkeypatch):
    """0.5 at the start, another 0.5 once the session runs past 30:59, and so on; the mic plays no part."""
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    monkeypatch.setattr(settings, "LIVE_TOKEN_GRACE_SECONDS", 60)
    uid = _user(db, tokens=5.0)
    sid = _session(db, uid)
    assert _settle(db, uid, sid).ok and _balance(db, uid) == 4.5                 # 0:00 -> 0.5
    _backdate(db, sid, 30 * 60 + 59)
    assert _settle(db, uid, sid).ok and _balance(db, uid) == 4.5                 # 30:59 -> still 0.5
    _backdate(db, sid, 31 * 60)
    assert _settle(db, uid, sid).ok and _balance(db, uid) == 4.0                 # after 30:59 -> 1.0
    _backdate(db, sid, 61 * 60)
    assert _settle(db, uid, sid).ok and _balance(db, uid) == 3.5                 # 61:00 -> 1.5
    assert _ledger(db, session_id=sid, kind="charge") == 3


def test_an_ended_session_is_charged_up_to_its_end_only(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    uid = _user(db, tokens=5.0)
    sid = _session(db, uid, started_ago_s=5 * 3600, ended_after_s=20 * 60)   # ended 20 minutes in, hours ago
    assert _settle(db, uid, sid).ok and _balance(db, uid) == 4.5


def test_ending_a_session_settles_the_time_it_ran(db, monkeypatch):
    from app.db.models import Session as LiveSession
    from app.services import session_lifecycle
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    uid = _user(db, tokens=5.0)
    sid = _session(db, uid)
    assert _settle(db, uid, sid).ok                              # block 0 at start
    _backdate(db, sid, 40 * 60)                                  # ends 40 minutes in, with no socket or answer since

    async def end():
        async with db() as s:
            row = await s.get(LiveSession, uuid.UUID(sid))
            await session_lifecycle.transition(s, row, "ended")
    asyncio.run(end())
    assert _balance(db, uid) == 4.0


def _create(Session, uid, live):
    from app.api.sessions import start_session
    from app.schemas.session import SessionCreate

    async def run():
        async with Session() as s:
            user = await s.get(User, uuid.UUID(uid))
            return await start_session(SessionCreate(company_name="c", role_name="r", live=live), None, user, s)
    return asyncio.run(run())


def test_starting_a_live_session_charges_half_a_token_at_once(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    uid = _user(db, tokens=1.0)
    row = _create(db, uid, live=True)
    assert _balance(db, uid) == 0.5 and _ledger(db, session_id=str(row.id), kind="charge") == 1
    _create(db, uid, live=False)                                 # saved afterwards (mock, history): free
    assert _balance(db, uid) == 0.5
    broke = _user(db, tokens=0.0)
    with pytest.raises(HTTPException) as exc:
        _create(db, broke, live=True)
    assert exc.value.status_code == 402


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


def test_enforce_is_the_default_mode():
    from app.core.config import Settings
    assert Settings.model_fields["ENTITLEMENT_MODE"].default == "enforce"


# --- Answers outside the live WebSocket (/answer, /answer/stream, /screenshot) --------------------

def _answer(Session, uid, sid=None):
    async def run():
        async with Session() as s:
            user = await s.get(User, uuid.UUID(uid))
        return await ent.check_answer(user, sid)
    return asyncio.run(run())


def test_session_answer_needs_a_paid_session_and_charges_block_zero_once(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    broke = _user(db, tokens=0.0)
    assert _answer(db, broke, _session(db, broke)).reason == "insufficient_tokens"
    rich = _user(db, tokens=1.0)
    sid = _session(db, rich)
    assert _answer(db, rich, sid).ok and _answer(db, rich, sid).ok
    assert _balance(db, rich) == 0.5 and _ledger(db, session_id=sid, kind="charge") == 1
    # The live WebSocket then reuses the block the answer paid for.
    assert _charge(db, rich, sid, 0).reason == "already_paid"


def test_session_answer_is_refused_once_the_next_half_hour_is_unpaid(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    uid = _user(db, tokens=0.5)
    sid = _session(db, uid)
    assert _answer(db, uid, sid).ok and _balance(db, uid) == 0.0
    _backdate(db, sid, ent.block_due_at(1))
    assert _answer(db, uid, sid).reason == "insufficient_tokens"


def test_sessionless_answers_use_a_daily_free_allowance(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    monkeypatch.setattr(settings, "FREE_SESSIONLESS_ANSWERS_PER_DAY", 2)
    uid = _user(db, tokens=3.0)            # tokens are for live time; they don't buy sessionless answers
    assert [_answer(db, uid).ok for _ in range(3)] == [True, True, False]
    assert _answer(db, uid).reason == "daily_free_used" and _balance(db, uid) == 3.0


def test_unlimited_shadow_and_billing_failure_never_block_answers(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    sub = _user(db, subscription_plan="lifetime")
    assert _answer(db, sub, _session(db, sub)).reason == "unlimited"
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "shadow")
    shadow = _user(db, tokens=0.0)
    assert _answer(db, shadow, _session(db, shadow)).ok
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")

    async def boom(*_a, **_k):
        raise RuntimeError("db down")
    monkeypatch.setattr(ent, "paid_blocks", boom)
    down = _user(db, tokens=0.0)
    assert _answer(db, down, _session(db, down)).reason == "check_failed"


def test_refused_answer_is_a_402_with_a_readable_message(db, monkeypatch):
    from app.api.answers import _enforce_answer_entitlement
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    uid = _user(db, tokens=0.0)

    async def run():
        async with db() as s:
            user = await s.get(User, uuid.UUID(uid))
        await _enforce_answer_entitlement(user, sid)
    sid = _session(db, uid)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(run())
    assert exc.value.status_code == 402 and "tokens" in exc.value.detail.lower()


def test_every_paid_answer_route_checks_tokens():
    import inspect
    from app.api import answers, screenshots
    for fn in (answers.generate_answer, answers.generate_answer_stream, screenshots.upload_screenshot):
        assert "_enforce_answer_entitlement" in inspect.getsource(fn), fn.__name__


# --- Free daily mock interview (server-side) -------------------------------------------------------

def _mock_row(Session, uid, *, asked=True, days_ago=0):
    async def run():
        from app.db.models import MockInterviewState
        async with Session() as s:
            s.add(MockInterviewState(user_id=uuid.UUID(uid), state="WAITING" if asked else "PLANNING", company="c",
                                     role="r", interview_type="Mixed", jd="", plan_json="[]", round=0, probes=0,
                                     history_json="[]", version=1, current_question="Q?" if asked else None,
                                     created_at=datetime.utcnow() - timedelta(days=days_ago)))
            await s.commit()
    asyncio.run(run())


def _mock_gate(Session, uid, legacy=False):
    async def run():
        async with Session() as s:
            user = await s.get(User, uuid.UUID(uid))
            return await ent.check_mock_start(s, user, legacy=legacy)
    return asyncio.run(run())


def test_one_free_mock_per_day_counted_on_the_server(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    monkeypatch.setattr(settings, "FREE_MOCK_INTERVIEWS_PER_DAY", 1)
    uid = _user(db, tokens=0.0)
    _mock_row(db, uid, days_ago=1)                 # yesterday's doesn't count
    _mock_row(db, uid, asked=False)                # a start whose first question failed doesn't count
    assert _mock_gate(db, uid).ok
    _mock_row(db, uid)
    assert _mock_gate(db, uid).reason == "daily_free_mock_used"


def test_legacy_mock_starts_count_too_and_unlimited_users_have_no_cap(db, monkeypatch):
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "enforce")
    uid = _user(db, tokens=0.0)
    assert _mock_gate(db, uid, legacy=True).ok
    assert not _mock_gate(db, uid, legacy=True).ok and not _mock_gate(db, uid).ok
    sub = _user(db, subscription_plan="lifetime")
    _mock_row(db, sub)
    _mock_row(db, sub)
    assert _mock_gate(db, sub).reason == "unlimited"


def test_mock_routes_check_the_daily_limit():
    import inspect
    from app.api import mock_interviews
    for fn in (mock_interviews.mock_session_start, mock_interviews.mock_interview_first_question):
        assert "_enforce_free_mock_limit" in inspect.getsource(fn), fn.__name__
