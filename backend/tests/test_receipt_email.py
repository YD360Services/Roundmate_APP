"""Payment receipt emails (services/receipt_email.py). No real email is sent: Resend is replaced by a mock."""
import asyncio
import logging
from datetime import datetime

import httpx

from app.core.config import settings
from app.services import receipt_email as rx

PAID_AT = datetime(2026, 12, 18, 10, 30)


def _send(monkeypatch, status=200, key="re_test_not_real", **kw):
    seen = {}
    real = httpx.AsyncClient

    def handler(request):
        seen["request"] = request
        return httpx.Response(status, json={"id": "e1"})

    def fake_client(*a, **k):
        k["transport"] = httpx.MockTransport(handler)
        return real(*a, **k)
    monkeypatch.setattr(httpx, "AsyncClient", fake_client)
    monkeypatch.setattr(settings, "RESEND_API_KEY", key)
    args = dict(to_email="buyer@example.test", name="Asha", plan_id="token_2", txnid="TXN9",
                tokens_balance=2.0, expires_at=None, paid_at=PAID_AT)
    args.update(kw)
    return asyncio.run(rx.send_payment_receipt(**args)), seen


def test_receipt_shows_the_server_catalogue_amounts():
    msg = rx.build_receipt(name="Asha", plan_id="token_2", txnid="TXN9", paid_at=PAID_AT,
                           tokens_balance=2.0, expires_at=None)
    for part in ("2 Tokens Pack", "\u20b9549", "GST (18%)", "\u20b999", "\u20b9648", "TXN9", "18 Dec 2026",
                 "2 session tokens (2 h of live interview time)", "balance is now 2 tokens"):
        assert part in msg["text"], part
    assert "2 Tokens Pack" in msg["subject"]


def test_subscription_receipt_says_until_when():
    msg = rx.build_receipt(name="", plan_id="monthly", txnid="T", paid_at=PAID_AT, tokens_balance=0,
                           expires_at=datetime(2027, 1, 17))
    assert "Unlimited live interview time for 30 days, until 17 Jan 2027" in msg["text"]
    assert "Your plan is unlimited." in msg["text"]


def test_name_is_escaped_in_html():
    msg = rx.build_receipt(name="<script>x</script>", plan_id="token_1", txnid="T", paid_at=PAID_AT,
                           tokens_balance=1, expires_at=None)
    assert "<script>" not in msg["html"] and "&lt;script&gt;" in msg["html"]


def test_sends_once_per_txnid_to_resend(monkeypatch):
    ok, seen = _send(monkeypatch)
    req = seen["request"]
    body = req.read().decode()
    assert ok and str(req.url) == rx.RESEND_URL
    assert req.headers["Authorization"] == "Bearer re_test_not_real"
    assert req.headers["Idempotency-Key"] == "receipt-TXN9"
    assert '"to":["buyer@example.test"]' in body.replace(" ", "")


def test_no_key_means_no_email(monkeypatch):
    ok, seen = _send(monkeypatch, key="")
    assert ok is False and "request" not in seen


def test_failures_never_raise_and_never_log_the_address_or_name(monkeypatch):
    lines = []

    class _Capture(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())
    handler = _Capture(level=logging.DEBUG)
    rx.logger.addHandler(handler)
    monkeypatch.setattr(rx.logger, "disabled", False)
    try:
        ok, _ = _send(monkeypatch, status=422)
    finally:
        rx.logger.removeHandler(handler)
    assert ok is False
    logged = " ".join(lines)
    assert "status=422" in logged and "buyer@example.test" not in logged and "Asha" not in logged
