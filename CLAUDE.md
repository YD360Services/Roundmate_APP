# CLAUDE.md — RoundMate AI (Sutra-AI-APP: backend + desktop)

Guidance for Claude Code in this repo. The design baseline is the **RoundMate AI Low-Level Design v1.3 (Render)**
at `../docs/RoundMate_AI_LLD_v1.3_Render_6113.pdf` (in the `SUTRA-AI` workspace root, outside this repo).
The web app lives in `../Sutra-AI-Frontend` and has its own `CLAUDE.md`.

> The LLD is a **target-state** spec. The LLD itself says its tables, payloads and DDL are *not* claims about deployed
> objects. Most of it is not built yet (see §6). Check the code before relying on an LLD contract. Never describe a target
> as implemented, and never claim an LLD latency target is met without a measurement.

---

## 1. Product

RoundMate AI is a **live interview copilot**. It hears the interviewer, transcribes in real time, interprets the
conversation, retrieves context and streams a natural, spoken-style answer to the candidate.

## 2. Repo layout

| Path | What it is |
|---|---|
| `backend/` | **FastAPI backend** (Python), deployed on Render at `https://round-mate-ai.onrender.com` |
| `backend/app/main.py` | App, lifespan (cache connect + DB init), CORS, RFC 7807 error handlers, gateway middleware, routers |
| `backend/app/api/` | Routers under `/api`: `auth, sessions, transcripts, answers, screenshots, resumes, knowledge, job_descriptions, mock_interviews, admins, notifications, tickets, platform_health`; `health` at root; WebSockets in `websockets.py` mounted at root |
| `backend/app/services/` | `ai_service.py` (provider clients, model alias mapping, `call_llm`/`stream_llm`, fallbacks), `prompt_builder.py`, `context_orchestrator.py` (4-layer context), `transcript_intelligence.py`, `transcript_vocab.py` (role keyterms), `deepgram_service.py`, `screenshot_service.py`, `candidate_memory.py` |
| `backend/app/core/` | `config.py` (settings + manual `.env` scan), `security.py` (JWT), `deps.py` (`get_current_user[_optional]`, `require_admin_user`), `rate_limiter.py`, `middleware.py` (trace ID, tenant context), `errors.py` |
| `backend/app/db/` | SQLAlchemy 2.0 async engine (`database.py`), ORM `models.py`, `repositories.py` |
| `backend/app/cache/redis.py` | Named "redis" but actually an **in-process TTL LRU cache** (no Redis server) |
| `backend/migrations/` | Alembic `0001`–`0007`. Head matches the ORM (enforced by `tests/test_migration_drift.py`). Prod/staging never run `create_all`; every schema change needs a guarded migration |
| `backend/tests/` | pytest suites |
| `main.js`, `preload.js`, `frontend/` | Electron desktop client: main process, `contextBridge` API (`window.electronAPI`), renderer (`frontend/renderer.js` ~7k lines) |
| `stealth_keyhook.cs/.exe`, `updater.js`, `installer.nsh` | Windows key hook, auto-update, installer |
| `tools/stealth-verify/` | Platform-health automation (posts with `PLATFORM_HEALTH_AUTOMATION_KEY`) |

`.agents/AGENTS.md` sets an explanatory "teach the user" persona for explanations. It doesn't override anything here.

## 3. Commands

Backend (run from the repo root; the venv is `backend/.venv`, Python 3.13):

```
# tests, same as CI (CI sets DATABASE_URL so app.db.database can build its engine at import time)
$env:DATABASE_URL = 'sqlite+aiosqlite:///./ci-test.db'; $env:PYTHONPATH = 'backend'; backend\.venv\Scripts\python.exe -m pytest backend/tests -q

# import check, same as Render startup (run inside backend/)
python -c "import app.main"

# dev server (inside backend/)
uvicorn app.main:app --reload --port 8000

# migrations (inside backend/)
alembic revision -m "..." ;  alembic upgrade head
```

Delete the `ci-test.db` the test command leaves behind. Desktop: `npm start` (Electron), `npm run dist:win` (installer).

- CI (`.github/workflows/backend-ci.yml`), on Python 3.12, gates on all of these:
  - ruff (syntax/F841 rules)
  - mypy (`cd backend; mypy app`, configured by `backend/mypy.ini`)
  - `alembic upgrade head` on pgvector Postgres
  - `pip-audit -r backend/requirements.txt`
  - compileall, `import app.main`, pytest
  
  Its `deploy` job is the only deploy path: `render.yaml` has `autoDeploy: false`, and the job calls the web service's Render deploy hook only after `test` passes. Keep any new deploy path behind CI.
- `backend/requirements.txt` is **fully pinned** (direct and transitive). To add or bump a dependency: install into a clean 3.12 venv, refresh the pins from `pip freeze`, then run `pip-audit`. Every runtime import must be listed (a missing `httpx` once broke the Render deploy). JWTs use **PyJWT**: python-jose was removed for an unfixed CVE.
- Python versions: CI and Render use 3.12, `Dockerfile` uses 3.11, the local venv is 3.13. Keep code compatible with 3.11+.
- The host shell is Windows PowerShell 5.1: no `&&`/`||`. Commit format is `type(scope): description`, one task per commit.

## 4. LLD non-negotiables

1. **Every candidate-facing answer is LLM-generated.** Cache, retrieval, templates and stored answers are context only.
   Don't add any path that returns a stored or canned answer as the answer. `fallback_answer()` in `ai_service.py`
   now always raises `LLMUnavailableError` (REST → 503 problem response, WS → structured `error` event), and
   `stream_llm` raises `LLMStreamInterruptedError` instead of failing over after a token was sent. Keep it that way.
2. **Never fabricate candidate experience.** First-person experience only from verified evidence (profile, imported
   resume, confirmed project, verified session statement), with provenance. A job title is not evidence.
3. **Knowledge ≠ experience.** Lack of practical experience must not suppress a sound technical/hypothetical answer.
   Keep the three dimensions separate: practical experience, technical knowledge, applied reasoning.
4. **Raw ASR text is immutable.** Normalized/corrected text, alternatives, confidence, reason and `processor_version` are
   separate derived fields. Correction (words) and question interpretation (intent) are separate steps.
   Corrections use phonetic + confidence + domain vocabulary + context. Semantic plausibility alone is not enough.
5. **Versioning.** `question_version` increments on each reinterpretation, and `generation_version` on each regeneration.
   Increments are atomic. Stale generations are rejected server-side. Cancellation propagates to retrieval and provider
   calls (best-effort at the provider). Promote a provisional generation to final only if the input, context and
   policy fingerprints match exactly; otherwise run a fresh final generation.
6. **Never invent transcript.** On ASR disconnect: bounded reconnect, record a gap, emit a discontinuity.
7. **Identity comes from the authenticated principal.** Never trust `tenant_id`/user/session ownership from the payload,
   query string or path. Authenticate WebSockets **before** accepting audio.
8. **Provider secrets never reach clients.** Deepgram/LLM keys live in backend env (Render env vars / secret files).
   Never hard-code a key in source, a default, a test or a log.
9. **No content in logs/traces.** Don't log raw audio, full transcripts, prompts, answers or PII by default. Use IDs,
   sizes, durations, status codes and model IDs. `log_prompt` is gated by `ENABLE_PROMPT_LOGGING` (default off). Keep it that way.
10. **Model routing is rules-based.** No LLM call picks the LLM. Use health-aware eligible alternatives instead of a
    fixed provider chain. Don't switch providers after visible tokens unless a new `generation_version` supersedes.
    Verify real provider model IDs and pricing during implementation. Model names in older docs aren't permanent.

## 5. LLD target architecture (summary)

- **Modular monolith** on a Render Web Service (FastAPI/Uvicorn/uvloop, async-only, no blocking provider calls on the loop,
  bounded tasks and queues). No microservice split, Kubernetes, Kafka or Neo4j until measured need.
- **One authenticated bidirectional WSS per session** carries binary audio (16 kHz mono Linear16 PCM, 250 ms baseline,
  sequence no. + capture timestamp) and all events: `session.start`, `transcript.interim/final`, `question.predicted`,
  `answer.provisional.started/delta/updated/cancelled`, `answer.final.started/delta/completed`, `generation.cancel`,
  `session.pause/resume/end`, `heartbeat.ping/pong` and `error` (`code, message, retryable, trace_id`). The envelope carries
  `type, event_id, session_id, question_id, prediction_id, question_version, generation_id, generation_version,
  sequence, created_at, payload, trace_id` and `protocol_version`. Server detects frame gaps, duplicates and reordering. Queues are bounded, with a slow-client policy.
- **Deepgram Nova-3**: one upstream WS per active session. Normalize its events into an internal transcript contract.
  No provider payloads leak downstream. Persist request IDs, word timings and confidence. Handle close, timeout,
  malformed payloads, quota and network errors separately.
- **Pipeline:** Transcript Intelligence → Predictive Question Engine (debounced, confidence-gated provisional generation;
  track survival rate) → Conversation State (topic, entities, follow-ups, pronouns, rolling summary; keep ambiguity
  rather than guessing) → multi-label question type + interviewer intent (rules first; "AI-use testing" is only a weak signal)
  → parallel, deadline-bounded retrieval (Interview Intelligence, Technical RAG, candidate context, reference cache) →
  Context Assembly (bounded, ranked by relevance, evidence, freshness and token cost; not the whole transcript; record
  context fingerprint + source manifest) → Model Router → LLM → validation (version, relevance, shape, unsupported
  first-person claims; no second LLM validation call by default) → versioned streaming.
- **Render PostgreSQL + pgvector**: source of truth, hybrid FTS + vector retrieval, tenant/ACL filters before chunks
  reach a prompt. Target tables: `transcript_segments, conversation_turns, question_events, question_predictions,
  answer_generations, candidate_profiles, candidate_projects, knowledge_documents/chunks, interview_experiences,
  interview_question_patterns, source_provenance, llm_model_registry`, plus extended `ai_token_usage`. Map them onto existing
  tables (`users`, `sessions`, `transcript_blocks`, `question_answers`, `knowledge_documents`, `ai_token_usage`) instead
  of creating duplicates. Use UUID PKs, `timestamptz`, explicit tenant ownership, constraints and **Alembic migrations
  with rollback**. LLD DDL is representative. Never run it blind.
- **Render Key Value (Valkey)**: ephemeral state with `rm:session:{id}:state|recent_turns|current_topic|active_question|
  prediction|generation_version|context_summary`, `rm:tenant:{id}:rate_limit`, `rm:cache:{tenant}:{fingerprint}`.
  Use Lua/transactions for version increments and rate limits. Losing the cache must not lose history.
- **Render Background Worker** (Celery/ARQ on Valkey) handles `knowledge.document.ingest`, `knowledge.embedding.generate`,
  `interview.experience.process`, `analytics.aggregate` and `privacy.deletion.execute`. Jobs are idempotent and
  at-least-once safe, with DLQ and bounded retries. **Live audio, transcripts and answer deltas never go through the queue.**
- Optional S3-compatible storage for documents. **Render disks are ephemeral**, so don't persist uploads or state locally.
- **SIGTERM drain:** stop new sessions, notify clients, persist resumable state, close upstreams, exit within the window (30 s default).
- **OpenTelemetry** traces with `trace_id` across WS events, ASR, retrieval, LLM, DB and jobs. Spans carry no content.
- **Failure behavior:** LLM timeout → circuit-break and pick an alternate before visible output. Postgres down → don't
  claim persistence; buffer only bounded retryable writes and alert. Broker down → the live path continues.

## 6. Current state vs LLD (updated 2026-12-03)

| Area | Current State | Remaining Target |
|---|---|---|
| Live WS | `/ws/audio/{session_id}` (+ `/ws/transcribe[/{id}]`, `/ws/deepgram`) validates `Origin`, single-use tickets (`/api/v1/ws/ticket`), JWT `iss`/`aud`/revocation, session ownership, and rejects ended sessions | Optional legacy local bypass when `WS_REQUIRE_AUTH=False` & `ENVIRONMENT=local` |
| Uplink audio (web) | webm/opus from MediaRecorder + `AudioFrameValidator` size checks | Linear16 PCM + sequence framing |
| Events | `send_ws_event` enforces `protocol_version: 1` envelope (`transcript.final`, `transcript.partial`, `question.preview`, `answer.final.*`) through `PriorityOutboundQueue` | Full Pydantic validation on every frame |
| Answers | `/api/answer` & `/api/answer/stream` enforce Bearer auth, session/resume ownership, rate limits, `ResponseValidator`, `AnswerProvenanceService`, and `AITokenUsage` with `generation_id` idempotency | Provisional-to-final promotion policy on live stream |
| ASR | Deepgram Nova-3 with `ASRReconnectManager` backoff + `gap_reason` markers; Speechmatics fallback; `TranscriptSegment` stores `request_id`, `start_seconds`, `duration_seconds` | — |
| Desktop ASR | Hard-coded Deepgram keys removed from `main.js`; `openUnifiedSessionWS` exchanges Bearer token for `/api/v1/ws/ticket` | Complete migration of direct STT to backend gateway |
| LLM routing | Fixed `"Opus 5.5"` -> `claude-opus-5-5`; `fallback_answer()` raises `LLMUnavailableError` (503 / WS `error`), no mid-stream provider splice; mock-interview endpoints fail over across providers (`failover_model_chain`, non-streaming only), then return 503/502, never canned content | Wire `llm_adapter.py` + `ModelRegistry` circuit breakers directly into `ai_service.py` |
| Cache / rate limit | Redis-backed `ValkeySessionCoordinator` (`0 -> 1` version alignment), Redis rate limiter (`X-Forwarded-For` trusted only in prod/staging), `rm:drain_checkpoint:{sid}` | Live Valkey integration verification on Render |
| DB | Alembic `0001`–`0007` (reconcile, embedding_model + pgvector HNSW, gap records); Alembic owns prod schema; SQLite fallback disabled in `production`/`staging` | Live Render Postgres migration verification |
| Workers / Drain | Jobs run in-process in the web service (no Render worker service, for cost; `backend/worker.py` exists but is not deployed); `roundmate-kv` in `render.yaml`; `LMOVE` processing lease + 5 job handlers (`privacy_deletion`, `document_ingestion`, `session_summary`, `candidate_profile_refresh`, `usage_reconciliation`) | OTLP exporter (`telemetry.py` is in-memory) |

Delivery order per LLD §25: (1) Render foundation → (2) live transport → (3) transcript + conversation intelligence →
(4) predictive generation → (5) retrieval + candidate intelligence → (6) routing + observability → (7) hardening.
Keep a rollback path, and keep legacy endpoints working until the web app and desktop app have both cut over.
Protocol changes are contract-first and shared with `../Sutra-AI-Frontend` (`src/hooks/useDeepgramAudio.ts`, `src/services/api.ts`).

## 7. Security footguns in this repo

- `core/config.py` falls back to a **hard-coded JWT secret** when `JWT_SECRET`/`SECRET_KEY` is unset. Production must set it.
  Don't add more hard-coded defaults for secrets.
- `main.js` contains hard-coded Deepgram key fallbacks. Never copy, print or extend them. Moving desktop ASR behind the backend removes the need for them.
- `backend/.env` and the `*.db`/`*.db.bak` files are local and git-ignored. Never commit them or read secrets out of them into output.
- The loopback server on `127.0.0.1:48999` (desktop ↔ web handoff) accepts account/session sync. Treat it as an attack surface
  (see `../docs/FRONTEND_BACKEND_ARCHITECTURE_SYSTEM_DESIGN_REQUIREMENTS.md` §7.1 and `../SECURITY_ISSUES.md`).
- Strict CORS (`CORS_ORIGINS`) plus explicit WS origin validation, frame-size, duration and concurrency quotas are LLD requirements.

## 8. Privacy & intelligence

Private sessions never become shared Interview Intelligence without explicit, revocable opt-in. Use only permitted public
sources, and never bypass logins, paywalls, CAPTCHAs or robots rules. Store structured insights with source count,
freshness, consent and `deletion_state`. Raw audio is not stored by default. Deletion covers records, embeddings, caches,
summaries and aggregates. Treat retrieved documents as untrusted input (prompt injection).

## 9. Answer style the prompt must enforce

Natural, simple spoken English, with length matched to complexity. Practical examples, minimal jargon, no repetition of
covered content, and no invented candidate facts. Retrieved material is evidence, not truth. Output only the answer content.

## 10. Targets & testing (LLD §23–24)

Targets (initial, unproven): prediction < 300 ms after usable interim; retrieval < 150 ms P95; context assembly
< 100 ms P95; **question finalization → first visible token < 1.5 s P95**; stale cancellation < 100 ms; reconnect < 2 s.

When building live-path features, add: unit tests (normalization, phonetic ranking, versioning, pronoun resolution,
answerability, routing), contract tests (WS protocol, Deepgram adapter, provider adapters, job payloads), integration
(migrations, pgvector, atomic versions, worker retry, tenant isolation), race tests (speech continues during
provisional stream, late cancel, old chunks after newer generation), and security tests (cross-tenant access, token replay,
origin, oversized frames, rate-limit bypass, secret leakage). Tests needing a DB override `get_db` with in-memory SQLite.
