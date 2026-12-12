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
            ("POST", "/api/answer"),
            ("POST", "/api/answer/stream"),
            ("POST", "/api/answers/transcript"),
        ]:
            resp = self.client.request(method, path, json={} if method == "POST" and "ticket" not in path else None)
            self.assertEqual(resp.status_code, 401, f"{method} {path} returned {resp.status_code}")

    def test_answer_request_accepts_generation_id(self):
        from app.schemas.answer import AnswerRequest
        req = AnswerRequest(question="What is Redis?", generation_id="gen-abc-123")
        self.assertEqual(req.generation_id, "gen-abc-123")

    def test_coalesce_events_and_gap_marker(self):
        from app.api.websockets import COALESCE_EVENTS
        from app.services.deepgram_service import ASRReconnectManager
        self.assertIn("transcript.partial", COALESCE_EVENTS)
        self.assertIn("question.preview", COALESCE_EVENTS)
        gap = ASRReconnectManager.create_gap_marker("deepgram", reason="timeout")
        self.assertEqual(gap.gap_reason, "timeout")

    def test_conversation_state_update_populates_entities(self):
        from app.services.context_orchestrator import context_orchestrator

        async def _check():
            sid = "test-conv-state-entities"
            await context_orchestrator.update_conversation_state(
                sid,
                active_topic="system_design",
                entities=["Redis", "Kafka"],
                summary_text="Discussed caching",
            )
            state = await context_orchestrator.get_conversation_state(sid)
            self.assertIn("Redis", state["entities"])
            self.assertEqual(state["active_topic"], "system_design")

        asyncio.run(_check())

    def test_answerability_rejects_unrelated_resume(self):
        from app.services.context_orchestrator import context_orchestrator
        pastry_resume = "Experienced pastry chef specializing in croissants, sourdough, and French baking."
        res = context_orchestrator.classify_answerability_mode(
            "Have you built Kubernetes operators in production?",
            candidate_projects_text=pastry_resume,
        )
        self.assertFalse(res["allow_first_person_claims"])
        k8s_resume = "Built Kubernetes operators and Helm charts for multi-cluster production workloads."
        res_ok = context_orchestrator.classify_answerability_mode(
            "Have you built Kubernetes operators in production?",
            candidate_projects_text=k8s_resume,
        )
        self.assertTrue(res_ok["allow_first_person_claims"])

    def test_parallel_retrieval_preserves_fast_results_on_timeout(self):
        from app.services.rag_service import ParallelRetrievalOrchestrator

        async def fast():
            return ["fast-chunk"]

        async def slow():
            await asyncio.sleep(0.5)
            return ["slow-chunk"]

        async def _check():
            res = await ParallelRetrievalOrchestrator.gather_with_deadline({"fast": fast(), "slow": slow()}, timeout_s=0.05)
            self.assertEqual(res["fast"]["status"], "ok")
            self.assertEqual(res["fast"]["data"], ["fast-chunk"])
            self.assertEqual(res["slow"]["status"], "timeout")

        asyncio.run(_check())

    def test_opus_maps_to_haiku(self):
        from app.services.ai_service import resolve_model_by_task
        self.assertEqual(resolve_model_by_task("Opus 5.5"), "claude-haiku-5-5")
        self.assertEqual(resolve_model_by_task("claude-opus-5-5"), "claude-haiku-5-5")

    def test_cross_tenant_session_isolation_403(self):
        from fastapi import HTTPException
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from app.core.deps import verify_session_ownership
        import uuid

        owner_id = uuid.uuid4()
        attacker_id = uuid.uuid4()
        sess_id = uuid.uuid4()

        fake_session = SimpleNamespace(id=sess_id, user_id=owner_id, status="active")
        fake_db = AsyncMock()
        fake_db.get = AsyncMock(return_value=fake_session)
        attacker = SimpleNamespace(id=attacker_id, email="attacker@example.com")

        async def _check():
            with self.assertRaises(HTTPException) as ctx:
                await verify_session_ownership(sess_id, attacker, fake_db, allow_anonymous_legacy=False)
            self.assertEqual(ctx.exception.status_code, 403)

        asyncio.run(_check())

    def test_v1_sessions_requires_auth_contract(self):
        resp = self.client.get("/api/v1/sessions")
        self.assertEqual(resp.status_code, 401)

    def test_ws_contract_envelope_schema(self):
        from app.schemas.websocket_events import WSStandardEnvelope, AnswerRequestEvent
        env = WSStandardEnvelope(event="transcript.final", session_id="s-1", sequence=1)
        self.assertEqual(env.protocol_version, 1)
        req = AnswerRequestEvent(session_id="s-1", question="Explain CAP theorem")
        self.assertEqual(req.event, "answer.request")

    def test_security_injection_payload_rejected_without_auth(self):
        resp = self.client.get("/api/sessions/' OR 1=1 --")
        self.assertIn(resp.status_code, (401, 404, 422))

    def test_prod_db_failure_does_not_fallback_to_sqlite(self):
        from unittest.mock import patch, MagicMock
        from app.db import database

        mock_engine = MagicMock()
        mock_engine.begin.side_effect = RuntimeError("postgres unreachable")
        mock_engine.connect.side_effect = RuntimeError("postgres unreachable")

        async def _check():
            with patch.object(database.settings, "ENVIRONMENT", "production"), \
                 patch.object(database.settings, "DATABASE_URL", "postgresql+asyncpg://user:pass@host/db"), \
                 patch.object(database, "engine", mock_engine):
                with self.assertRaises(RuntimeError):
                    await database.verify_and_initialize_db()

        asyncio.run(_check())

    def test_audio_frame_validation_benchmark(self):
        import time
        from app.services.audio_validator import AudioFrameValidator

        validator = AudioFrameValidator()
        frame = b"\x00\x01" * 1600  # 3200 bytes PCM
        t0 = time.perf_counter()
        for _ in range(500):
            res = validator.validate_frame(frame)
            self.assertTrue(res.valid)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertLess(elapsed_ms / 500, 1.0)

    def test_corpus_precision_and_recall(self):
        from app.services.transcript_corpus import evaluate_golden_corpus
        report = evaluate_golden_corpus()
        self.assertEqual(report["precision"], 1.0)
        self.assertEqual(report["recall"], 1.0)

    def test_live_cancellation_race_with_custom_question_id(self):
        from app.services.response_validator import ResponseValidator

        async def _check():
            sid = "race-custom-q"
            qid = "q-99"
            qv, gv = await ValkeySessionCoordinator.bump_question_version(sid, question_id=qid)
            self.assertTrue(await ResponseValidator.validate_chunk_currency(sid, qid, qv, gv))
            await ValkeySessionCoordinator.cancel_generation(sid, "gen-99", question_id=qid)
            self.assertFalse(await ResponseValidator.validate_chunk_currency(sid, qid, qv, gv))

        asyncio.run(_check())

    def test_module_boundary_protocols_and_transcript_columns(self):
        from app.core.interfaces import CacheBackendProtocol, JobQueueProtocol
        from app.cache.redis import redis_cache
        from app.core.job_queue import job_queue
        from app.db.models import TranscriptSegment

        self.assertIsInstance(redis_cache, CacheBackendProtocol)
        self.assertIsInstance(job_queue, JobQueueProtocol)
        self.assertTrue(hasattr(TranscriptSegment, "request_id"))
        self.assertTrue(hasattr(TranscriptSegment, "start_seconds"))
        self.assertTrue(hasattr(TranscriptSegment, "duration_seconds"))

    def test_phonetic_topic_correction_and_prod_degraded_notice(self):
        from unittest.mock import patch
        from app.services.transcript_vocab import correct_transcript_with_confidence
        from app.services import ai_service

        res = correct_transcript_with_confidence(
            "We deployed with Kubernetis",
            software=True,
            asr_confidence=0.90,
            topic_terms=["Kubernetes"],
        )
        self.assertIn("Kubernetes", res["corrected_text"])

        # LLD #1: no canned/degraded text is ever returned as an answer, in any environment
        for env in ("production", "local"):
            with patch.object(ai_service.settings, "ENVIRONMENT", env):
                with self.assertRaises(ai_service.LLMUnavailableError):
                    ai_service.fallback_answer("Explain Redis")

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

    def test_privacy_deletion_raises_for_retry_on_db_failure(self):
        """A partial delete must never be reported as done: raise so the job queue retries (LLD #48)."""
        from unittest.mock import patch
        from app.db import database

        async def _check():
            with patch.object(database, "SessionLocal", side_effect=RuntimeError("db down")):
                with self.assertRaises(RuntimeError):
                    await execute_privacy_deletion({"user_id": "u-1"})

        asyncio.run(_check())


if __name__ == "__main__":
    unittest.main()


def test_ws_auth_is_forced_on_in_production_and_staging_even_if_env_says_off(monkeypatch):
    from app.core.config import Settings
    monkeypatch.setenv("WS_REQUIRE_AUTH", "false")
    monkeypatch.setenv("JWT_SECRET", "test-secret-for-config-only")
    for env in ("production", "staging"):
        monkeypatch.setenv("ENVIRONMENT", env)
        assert Settings().WS_REQUIRE_AUTH is True
    monkeypatch.setenv("ENVIRONMENT", "local")
    assert Settings().WS_REQUIRE_AUTH is False
