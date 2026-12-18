"""Sign-up confirmation and password-reset codes (api/firebase_auth.py + services/auth_email.py).
Resend and Firebase are faked: no real email is sent and no Firebase account is touched."""
import asyncio
import json
import logging
import re
import uuid

import httpx
import pytest
from fastapi import HTTPException

from app.api import firebase_auth as fa
from app.core.config import settings
from app.services import auth_email, firebase_admin_api


def _email():
    return f"user-{uuid.uuid4().hex[:8]}@example.test"


@pytest.fixture
def mail(monkeypatch):
    """Fake Resend: records each email; returns the list."""
    sent = []
    real = httpx.AsyncClient

    def handler(request):
        sent.append(json.loads(request.read().decode()))
        return httpx.Response(200, json={"id": "e1"})

    def fake_client(*a, **k):
        k["transport"] = httpx.MockTransport(handler)
        return real(*a, **k)
    monkeypatch.setattr(httpx, "AsyncClient", fake_client)
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_not_real")
    return sent


@pytest.fixture
def firebase(monkeypatch):
    """Fake Firebase admin calls; records what was changed."""
    calls = {"verified": [], "password": [], "accounts": {}}

    async def mark(uid):
        calls["verified"].append(uid)

    async def setpw(uid, pw):
        calls["password"].append((uid, pw))

    async def lookup(email):
        return calls["accounts"].get(email)
    monkeypatch.setattr(firebase_admin_api, "mark_email_verified", mark)
    monkeypatch.setattr(firebase_admin_api, "set_password", setpw)
    monkeypatch.setattr(firebase_admin_api, "lookup_by_email", lookup)
    return calls


def _signed_in_as(monkeypatch, email, uid="fb-uid-1", verified=False):
    async def fake_verify(token):
        return {"sub": uid, "email": email, "email_verified": verified, "name": "Asha"}
    monkeypatch.setattr(fa, "verify_firebase_id_token", fake_verify)


def _code(mail_item):
    return re.match(r"(\d{6}) is your", mail_item["subject"]).group(1)


def run(coro):
    return asyncio.run(coro)


def test_signup_code_confirms_the_email_once(mail, firebase, monkeypatch):
    email = _email()
    _signed_in_as(monkeypatch, email)
    assert run(fa.send_email_code(fa.EmailCodeRequest(id_token="t"))) == {"sent": True}
    assert len(mail) == 1 and mail[0]["to"] == [email]
    assert mail[0]["from"] == settings.AUTH_EMAIL_FROM and "no-reply@roundmateai.com" in mail[0]["from"]
    code = _code(mail[0])
    assert code in mail[0]["text"] and code in mail[0]["html"]

    assert run(fa.verify_email_code(fa.EmailCodeConfirm(id_token="t", code=code))) == {"verified": True}
    assert firebase["verified"] == ["fb-uid-1"]
    with pytest.raises(HTTPException) as e:          # single use
        run(fa.verify_email_code(fa.EmailCodeConfirm(id_token="t", code=code)))
    assert e.value.status_code == 400


def test_code_for_one_account_cannot_confirm_another(mail, firebase, monkeypatch):
    email = _email()
    _signed_in_as(monkeypatch, email, uid="owner")
    run(fa.send_email_code(fa.EmailCodeRequest(id_token="t")))
    code = _code(mail[0])
    _signed_in_as(monkeypatch, email, uid="someone-else")
    with pytest.raises(HTTPException) as e:
        run(fa.verify_email_code(fa.EmailCodeConfirm(id_token="t", code=code)))
    assert e.value.status_code == 400 and firebase["verified"] == []


def test_five_wrong_tries_burn_the_code(mail, firebase, monkeypatch):
    email = _email()
    _signed_in_as(monkeypatch, email)
    run(fa.send_email_code(fa.EmailCodeRequest(id_token="t")))
    code = _code(mail[0])
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(auth_email.MAX_TRIES):
        with pytest.raises(HTTPException):
            run(fa.verify_email_code(fa.EmailCodeConfirm(id_token="t", code=wrong)))
    with pytest.raises(HTTPException):               # even the right code is gone now
        run(fa.verify_email_code(fa.EmailCodeConfirm(id_token="t", code=code)))
    assert firebase["verified"] == []


def test_one_code_a_minute(mail, firebase, monkeypatch):
    email = _email()
    _signed_in_as(monkeypatch, email)
    run(fa.send_email_code(fa.EmailCodeRequest(id_token="t")))
    with pytest.raises(HTTPException) as e:
        run(fa.send_email_code(fa.EmailCodeRequest(id_token="t")))
    assert e.value.status_code == 429 and len(mail) == 1


def test_already_confirmed_sends_nothing(mail, firebase, monkeypatch):
    _signed_in_as(monkeypatch, _email(), verified=True)
    assert run(fa.send_email_code(fa.EmailCodeRequest(id_token="t")))["already_verified"] is True
    assert mail == []


def test_no_resend_key_means_503(mail, firebase, monkeypatch):
    monkeypatch.setattr(settings, "RESEND_API_KEY", "")
    _signed_in_as(monkeypatch, _email())
    with pytest.raises(HTTPException) as e:
        run(fa.send_email_code(fa.EmailCodeRequest(id_token="t")))
    assert e.value.status_code == 503


def test_reset_same_answer_for_unknown_and_social_only_accounts(mail, firebase):
    social = _email()
    firebase["accounts"][social] = {"localId": "g1", "providerUserInfo": [{"providerId": "google.com"}]}
    for email in (_email(), social):
        assert run(fa.send_reset_code(fa.ResetCodeRequest(email=email))) == {"sent": True}
    assert mail == []


def test_reset_code_sets_the_new_password(mail, firebase):
    email = _email()
    firebase["accounts"][email] = {"localId": "pw1", "providerUserInfo": [{"providerId": "password"}]}
    assert run(fa.send_reset_code(fa.ResetCodeRequest(email=email.upper()))) == {"sent": True}
    code = _code(mail[0])
    assert "password reset" in mail[0]["subject"]
    with pytest.raises(HTTPException) as e:          # weak password refused before the code is used
        run(fa.confirm_reset_code(fa.ResetCodeConfirm(email=email, code=code, new_password="short")))
    assert e.value.status_code == 400
    assert run(fa.confirm_reset_code(fa.ResetCodeConfirm(email=email, code=code, new_password="a-good-password"))) == {"reset": True}
    assert firebase["password"] == [("pw1", "a-good-password")]


def test_codes_for_reset_and_signup_are_separate(mail, firebase, monkeypatch):
    email = _email()
    firebase["accounts"][email] = {"localId": "fb-uid-1", "providerUserInfo": [{"providerId": "password"}]}
    run(fa.send_reset_code(fa.ResetCodeRequest(email=email)))
    reset_code = _code(mail[0])
    _signed_in_as(monkeypatch, email)
    with pytest.raises(HTTPException):
        run(fa.verify_email_code(fa.EmailCodeConfirm(id_token="t", code=reset_code)))


def test_logs_never_carry_the_email_or_code(mail, firebase, monkeypatch):
    lines = []

    class _Capture(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())
    handler = _Capture(level=logging.DEBUG)
    old_levels = [(lg, lg.level) for lg in (auth_email.logger, fa.logger)]
    for lg in (auth_email.logger, fa.logger):
        lg.addHandler(handler)
        lg.setLevel(logging.DEBUG)
        monkeypatch.setattr(lg, "disabled", False)
    try:
        email = _email()
        _signed_in_as(monkeypatch, email)
        run(fa.send_email_code(fa.EmailCodeRequest(id_token="t")))
        code = _code(mail[0])
        run(fa.verify_email_code(fa.EmailCodeConfirm(id_token="t", code=code)))
    finally:
        for lg, level in old_levels:
            lg.removeHandler(handler)
            lg.setLevel(level)
    logged = " ".join(lines)
    assert lines and email not in logged and code not in logged
