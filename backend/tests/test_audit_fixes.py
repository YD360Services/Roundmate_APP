"""
Live-path security, contract, and regression tests for the 43 Partial audit fixes.
"""
import asyncio
import base64
import json
import hmac
import hashlib
import unittest
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient

import app.main
from app.core.config import settings
from app.core.security import decode_token_claims
from app.cache.redis import ValkeySessionCoordinator
from app.core.job_queue import job_queue, execute_privacy_deletion


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_jwt(payload: dict) -> str:
    h = _b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    p = _b64u(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(settings.JWT_SECRET.encode(), f"{h}.{p}".encode("ascii"), hashlib.sha256).digest()
    return f"{h}.{p}.{_b64u(sig)}"


class TestAuditFixes(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app.main.app)

    def test_jwt_requires_iss_and_aud(self):
        exp = int((datetime.now(timezone.utc) + timedelta(minutes=10)).timestamp())
        token_no_iss = _sign_jwt({"sub": "user-1", "exp": exp, "aud": settings.JWT_AUDIENCE})
        token_no_aud = _sign_jwt({"sub": "user-1", "exp": exp, "iss": settings.JWT_ISSUER})
        token_valid = _sign_jwt({
            "sub": "user-1",
            "exp": exp,
            "iss": settings.JWT_ISSUER,
            "aud": settings.JWT_AUDIENCE,
        })
        self.assertIsNone(decode_token_claims(token_no_iss))
        self.assertIsNone(decode_token_claims(token_no_aud))
        self.assertIsNotNone(decode_token_claims(token_valid))

    def test_protected_rest_endpoints_reject_anonymous(self):
        for method, path in [
            ("GET", "/api/sessions"),
            ("GET", "/api/resumes"),
            ("GET", "/api/knowledge"),
            ("GET", "/api/job-descriptions"),
            ("POST", "/api/v1/ws/ticket?session_id=test-sess"),
        ]:
            resp = self.client.request(method, path)
            self.assertEqual(resp.status_code, 401, f"{method} {path} returned {resp.status_code}")

    def test_readiness_endpoint(self):
        resp = self.client.get("/ready")
        self.assertIn(resp.status_code, (200, 503))
        self.assertIn("status", resp.json())

    def test_ws_question_version_alignment(self):
        async def _check():
            sid = "test-ws-ver-align"
            q_ver, _ = await ValkeySessionCoordinator.bump_question_version(sid, question_id="q-42")
            got_q_ver, _ = await ValkeySessionCoordinator.get_state(sid, question_id="q-42")
            self.assertEqual(got_q_ver, q_ver)

        asyncio.run(_check())

    def test_all_five_job_handlers_registered(self):
        expected = {
            "privacy_deletion",
            "document_ingestion",
            "session_summary",
            "candidate_profile_refresh",
            "usage_reconciliation",
        }
        self.assertTrue(expected.issubset(set(job_queue._handlers.keys())))

    def test_privacy_deletion_returns_partial_error_on_db_failure(self):
        from unittest.mock import patch
        from app.db import database

        async def _check():
            with patch.object(database, "SessionLocal", side_effect=RuntimeError("db down")):
                res = await execute_privacy_deletion({"user_id": "u-1"})
                self.assertEqual(res["status"], "partial_error")

        asyncio.run(_check())


if __name__ == "__main__":
    unittest.main()
