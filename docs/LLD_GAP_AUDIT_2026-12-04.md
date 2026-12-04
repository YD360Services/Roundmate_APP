# RoundMate backend vs LLD v1.1–v1.3: gap audit (2026-12-04)

**Scope:** what was actually checked: the backend source (`backend/app`, `worker.py`, `migrations/`), `render.yaml`, CI workflows and docs in this repo.
**Not inspected:** the live Render services, the production Postgres schema and Valkey (I had no access), and the LLD PDF itself (it isn't in the workspace). The 68 requirements you pasted were used as the spec.
**Verification run:** compileall and `import app.main` pass. **78/78 pytest pass** (isolated copy, no real keys, SQLite). A probe script and an Alembic-vs-ORM diff confirmed the findings marked ✅*verified*. Docker wasn't running, so no Postgres/pgvector test was done.

Status key: **IMPL** implemented · **PART** partial · **MISS** missing · **DUP** duplicated · **CONF** conflicting (code contradicts LLD, or code contradicts code/docs) · **DEAD** written but not wired into any live path.

---

## 0. Stop-ship findings (fix before anything else)

| # | Finding | Evidence | Verified |
|---|---|---|---|
| S1 | **Account takeover via desktop sync relay.** `POST /api/auth/sync-session` and `GET /api/auth/sync-session?email=` have no auth. Anyone can read a victim's `token` by email, or plant a token. | `app/api/auth.py` `pending_sync_sessions` | ✅ probe returned the stored token |
| S2 | **Unauthenticated logout of any user by email** (`/auth/force-logout`, `/auth/logout`). Also `/auth/check-existing-session` and `/auth/check-session` leak account existence and device by email. `check-session` hard-codes an admin whitelist that always returns valid. | `auth.py:208-345` | ✅ victim token cleared |
| S3 | **Cross-user WebSocket mixing.** `/ws/transcribe` → `"default_session"` and `/ws/deepgram` → `"legacy-session-id"`: every user shares one session id, so they share the outbound queue (last connect wins), transcript cache key and version keys. `/api/v1/ws/ticket` issues tickets for any non-UUID id. | `websockets.py:1129-1160` | ✅ tickets issued for both shared ids |
| S4 | **WS handshake accepts non-existent sessions.** `_check_session_active` returns True when the session row is missing or the id isn't a UUID. In local/test with no creds it's fully anonymous. Each accepted socket opens a billed Deepgram stream. | `websockets.py:_check_session_active` | code read |
| S5 | **Deepgram URL parameter injection.** The client's `?language=` goes into the Deepgram URL un-encoded (`lang.split("-")[0]`), so a caller can append arbitrary Deepgram query params. | `deepgram_service.py:get_websocket_url` | code read |
| S6 | **Google access-token audience not checked.** `/auth/google` accepts any Google access token (from any OAuth client) via `userinfo` and doesn't check `aud`/`azp` or `email_verified`. It also links by email if the `sub` differs. | `auth.py:37-110` | code read |
| S7 | **Canned/“degraded” text streamed as the answer.** `fallback_answer()` returns hard-coded answers (local) or `[Service Degraded]…` (prod) as answer tokens. On the WS path that text is persisted to `question_answers`. Breaks LLD non-negotiable #1. | `ai_service.py:170`, `websockets.py:_persist_qa` | code read |
| S8 | **Mid-stream provider splicing.** `stream_llm` failover keeps yielding into the same stream after tokens have been sent (e.g. OpenAI → gpt-4o-mini), with no new `generation_version`. | `ai_service.py:760-790` and the other branches | code read |
| S9 | **Rate limit bypass.** In prod/staging the limiter keys on the *first* `X-Forwarded-For` entry, which the client controls. It also runs as a route-level dependency *before* auth, so it is always IP-keyed. Only `/answer` and `/answer/stream` are limited at all. | `rate_limiter.py:79-85` | code read |
| S10 | **Client-supplied tenant in context.** Middleware sets `tenant_id` from the `x-tenant-id` header. It is only overwritten for JWT users, not for session-token users (the main web/desktop path). | `middleware.py:36`, `deps.py:_user_from_session_token` | code read; current consumers are few, but it's a trap |


### Phase 0 status (2026-12-04, uncommitted working tree)

All of S1–S10 are fixed in code, with regression tests in `backend/tests/test_phase0_security.py`. Phase 0 item 7 is also done:

- **Tooling:** ruff is clean on CI's rules. mypy is clean: 0 errors in 61 files, down from 68 errors, with `backend/mypy.ini`. CI now **gates** on mypy and pip-audit (`|| true` removed).
- **Pinned dependencies:** `backend/requirements.txt` pins direct and transitive packages, resolved on Python 3.12.
- **JWT library:** `python-jose` is replaced with `PyJWT`. python-jose had CVE-2026-85394 with no fix, and pulled in `ecdsa` (CVE-2024-23342). `pip-audit` now reports no known vulnerabilities.
- **Deploy gating:**
  - The ungated `render-deploy.yml` is removed.
  - `render.yaml` sets `autoDeploy: false` on `roundmate-backend`.
  - The only deploy path is `backend-ci.yml` → `deploy`, which needs `test` to pass and calls the web hook (`RENDER_DEPLOY_HOOK_URL` or `RENDER_BACKEND_DEPLOY_HOOK_URL`).
  - The separate `roundmate-worker` service was removed from `render.yaml` because it isn't used (cost). Jobs run in-process in the web service via the `job_queue` started in the lifespan. `backend/worker.py` still works if a worker is added back.
- **Mock interview (§4.1 / LLD canned-content rule):**
  - The canned opening question, word-count heuristic scores and template "suggested answer" (it invented "throughput +40%") are removed.
  - Each call now fails over across configured providers via `ai_service.failover_model_chain`: requested model → task default → Gemini → Groq → OpenAI → Anthropic → xAI, with 25 s per attempt.
    - Failover is safe because these calls don't stream. `stream_llm` still never switches models after visible output.
  - Only when every provider fails: down → 503 `LLM_UNAVAILABLE`; answered but unusable → 502 `LLM_BAD_OUTPUT`. Empty history → 422.
  - The TTS `model` param is validated (it was query-string injectable).
  - Tests: `tests/test_mock_interview_no_canned.py`.
- **Bugs fixed along the way (found by mypy):**
  - Document-ingestion job passed `content=` instead of `text=`, so it would have raised `TypeError` on every job.
  - `llm_adapter` passed an unsupported `temperature` kwarg to `stream_llm`.
  - The WS orchestrator read nonexistent `Session.resume_content` attributes.
- **Not yet addressed:**
  - `/api/mock-interview/*` and `/api/tts/speak` are unauthenticated, so anyone can spend LLM and Deepgram credit. The web app calls them without a bearer token, so fixing this needs a coordinated frontend change.
  - The web app (`MockInterview.tsx`) still has its own local canned fallbacks (`buildLocalFeedback`, `mockQuestionBank`).
  - Postgres-backed CI (Alembic on pgvector) was not run locally: Docker was unavailable.


### Phases 1–7 status (2026-12-04, uncommitted; 145 tests, ruff/mypy/pip-audit clean)

Code-side work for each phase is done. What's still open is listed under each phase.

**Phase 1 — schema**
- `0005_baseline_reconcile`: guarded creation of the 6 tables and 9 columns that only existed via `create_all`. Re-running over a `create_all`-built DB is a no-op (tested). Its downgrade is refused on Postgres.
- Prod/staging startup no longer runs `create_all` or ad-hoc ALTERs. The old startup log also printed the DB URL, which can include the password; that log line is gone.
- `0006`:
  - Adds `semantic_embeddings.embedding_model`.
  - On Postgres, adds `embedding_vec vector(768)` with an HNSW cosine index.
  - Retrieval compares only same-model vectors and uses pgvector on Postgres. This fixed mixed OpenAI/Gemini/hash vector spaces, and the hash fallback using per-process `hash()`.
- `0007`: transcript gap columns.
- Tests: `test_migration_drift.py` covers head vs ORM, the round-trip, and the create_all no-op.
- **Open:**
  - The VARCHAR(36)→uuid and timestamptz conversions need a prod schema snapshot.
  - Legacy embedding rows (NULL model) are FTS-only until re-indexed.

**Phase 2 — foundation**
- `create_app()` factory.
- JSON logs with redaction and `trace_id` (default in prod/staging), with redacted tracebacks.
- Prod/staging read config only from env vars, never `.env` files.
- WS envelope: `protocol_version` is always the integer 1, and `trace_id` is on every event.
- **Open:** OTLP exporter; ARQ migration.

**Phase 3 — live transport**
- Per-user concurrent socket quota (Valkey, default 3, close code 4429).
- Socket duration cap (default 4 h, close code 4408).
- ASR disconnects are persisted as gap segments (no invented text) and emit a `transcript.gap` event.
- On SIGTERM, `SERVER_DRAINING` is sent to clients before uvicorn closes sockets, and new sockets are refused. `--timeout-graceful-shutdown 25`.
- **Open:** PCM framing with seq/ts. This needs web and desktop client changes.

**Phase 4 — routing**
- `ModelRegistry` circuit breakers now drive `failover_model_chain` (unhealthy providers go last).
- REST and WS answer streams fail over across providers only before the first token (`stream_llm_with_failover`). Mock-interview calls record breaker outcomes.
- DB-backed registry: `llm_model_registry` is seeded from the in-code defaults on first start, then used as the source of truth at startup.
  - The table drives prices (usage cost), context and streaming support. `is_active=false` stops routing to a model.
  - Unknown providers are ignored.
- **Open:** the seeded prices are the old defaults and are **not verified** against provider price lists. Edit the table rows to set real prices.

**Phase 5 — lifecycle**
- The WS path writes `answer_generations` (started/completed/superseded/cancelled/failed) with a context fingerprint, and `question_events` per version.
- Multi-label classifier:
  - 11 question types plus multiple domains, ranked by confidence, using whole-word matching.
  - Reports answer dimensions (experience / knowledge / reasoning).
  - Fixed a `TypeError` in `context_service`, which joined label dicts as strings.
- Candidate facts from resumes:
  - Rules-based, with provenance (resume id + exact source line).
  - Imported facts stay unverified until the user confirms them; user-confirmed facts are kept on refresh.
  - Refresh runs on resume upload, activate and delete.
  - Source-tagged evidence is given to the prompt and to answerability checks.
- **Open:** provisional-answer producer and the exact-fingerprint promotion policy.

**Phase 6 — retrieval and privacy**
- ACL is applied before ranking. Vector search returns only the caller's rows; unowned rows only with `include_public`.
- FTS previously searched every user's rows when no user was given; now it returns nothing.
- Ingestion without an owner is rejected for private types.
- Privacy deletion now also covers `question_events`/`predictions`, notifications, per-session and login Valkey keys, and the WS quota counter. `ai_token_usage` is de-identified.
- Failures raise so the job retries.
- Support tickets and email-keyed notifications are deleted too. The email is resolved server-side and never put in the job payload.
- **Open:** versioned evidence cache; durable consent.

**Phase 7 — hardening**
- Race tests: concurrent version bumps, stale generation.
- Security tests: ticket replay, cross-session use, concurrent consume, oversized frames.
- The DLQ is durable in Valkey (`rm:arq:dlq`), and stored errors carry no payload text.
- Runbook corrected.
- **Open, needs time or live systems:** golden answer set, performance P95s, backup/restore and outage drills, staged cutover.

**Not addressed:**
- `/api/mock-interview/*` and `/api/tts/speak` authentication. It needs a web-app change.

---

## 1. Schema reconciliation (as found)

| Fact | Detail |
|---|---|
| Migration framework | Alembic `0001→0004` **plus** `Base.metadata.create_all()` **plus** ad-hoc `ALTER TABLE` at every app/worker start (`database.py:verify_and_initialize_db`). Two owners = drift. |
| Drift ✅*verified* | Head lacks `users.active_session_token/active_device_type/last_active_at`, `sessions.summary`, 5 `resumes` summary columns, and the tables `mock_interviews, admin_emails, notifications, support_tickets, platform_health_checks, semantic_embeddings` (exist only via `create_all`). |
| PK/type conflict | ORM `GUID` maps to native `UUID` on Postgres, but migration `0002` creates `id` (and `candidate_projects.profile_id`) as `VARCHAR(36)`. On a Postgres built by Alembic, asyncpg inserts of `uuid.UUID` into these columns will **likely fail** (not tested: no Postgres). Affects `transcript_segments, answer_generations, ai_token_usage(if new), candidate_*, source_provenance, llm_model_registry`. |
| Pre-deploy risk | `render.yaml` runs `alembic upgrade head` pre-deploy. If prod tables were first made by `create_all` and never `alembic stamp`ed, `0001` fails with "table exists". **Must check `alembic_version` on prod before next deploy.** |
| Keys/scope | New LLD tables use `session_id VARCHAR(255)` with no FK to `sessions`, nullable `tenant_id`, no composite uniques (e.g. `(session_id, question_id, question_version)`), naive `DateTime` (not `timestamptz`). Downgrade of `0002` drops tables (destructive, data loss). |
| pgvector | `0004` only runs `CREATE EXTENSION vector`. **No vector column or index exists.** Embeddings are JSON text in `semantic_embeddings.embedding_json` and similarity is computed in Python. The HNSW/GIN described in `ARCHITECTURE_V2_BASELINE.md` is not built. |
| Tenant model | Tenant = user id (`PrincipalContext.tenant_id = str(user.id)`). No tenants/roles/entitlements tables. |

**Additive vs breaking:** adding the missing columns/tables to Alembic is additive (use `IF NOT EXISTS` guards + `stamp` on existing DBs). Changing `VARCHAR(36)`→`UUID` on the LLD tables is **breaking**: it needs `USING id::uuid` casts, a backfill check for non-UUID `session_id` values (e.g. `legacy-session-id`), and a tested downgrade. Do it only after a prod snapshot dump has been restored to staging.

---

## 2. Traceable gap matrix (68 requirements)

| # | Requirement | Status | Evidence / gap |
|---|---|---|---|
| 1 | Repo/LLD audit, gap matrix | PART | This document. Render/prod not inspected. |
| 2 | Prod schema reconciliation | PART | §1. Prod DB not inspected; drift + PK conflict found in code. |
| 3 | Module breakdown (12 domains) | PART/DUP | Flat `services/`. Overlaps: `context_service` vs `context_orchestrator`, `ai_service` vs `llm_adapter`, `ModelRegistry` (memory) vs `llm_model_registry` table, `transcript_vocab` vs `transcript_intelligence`. `core/interfaces.py` declares protocols nothing implements. |
| 4 | Typed config, fail-fast, redaction | PART/CONF | `pydantic-settings`, but also a hand-rolled `.env` scanner over 10 paths (prod can read stray files). Validation covers only JWT_SECRET and DATABASE_URL. `REDIS_URL`, `ENABLE_PROMPT_LOGGING`, Google OAuth, OTel are read via `os.getenv` outside Settings. `DEEPGRAM_MODEL=nova-2` is unused and conflicts with nova-3 in code. Model defaults (`gemini-3.8-flash-lite-tts`, `gpt-5.6-luna`) are unverified. `INITIAL_ADMIN_EMAILS` hard-codes personal emails. `redacted_summary` is OK. |
| 5 | App factory, DI, lifespan, health/ready, request IDs, envelopes | PART | No factory (module-level `app`). Lifespan OK. `/health` + `/ready` exist. Trace ID header OK, but the incoming `traceparent` is copied raw. RFC7807 errors OK. No response envelope. `print()` banner on import of `ai_service`. The web process also starts job workers. |
| 6 | Token validation (sig/iss/aud/exp/alg) | PART | JWT: alg pinned, exp/iss/aud checked manually, jti revocation via cache (lost on restart without Valkey). **But the main auth is an opaque `active_session_token`: no expiry, stored plaintext, one per user.** The OAuth signing key falls back to a hard-coded string. External `sub` is mapped by `uuid5` (internal id derived from external id, not separate). |
| 7 | Centralized authorization | PART | `verify_session_ownership` exists and is used in sessions. Admin = email list. No roles/entitlements. S3/S4/S10 violate it. |
| 8 | /api/v1 contracts, OpenAPI, pagination, idempotency, shared TS types | PART/DUP | Every router is mounted twice (`/api` and `/api/v1`). No pagination standard, no `Idempotency-Key`, no shared TS types or contract tests. |
| 9 | Migration ownership/CI checks | CONF | §1. CI runs `alembic upgrade head` on SQLite only. No autogenerate-diff check. |
| 10 | Interview state machine | PART | `created/active/paused/completed/ended` with REST pause/resume/end. No WS pause/resume/end. Two terminal states (`completed`,`ended`) overlap. No timestamps for pause. No retention. Same-state = idempotent OK. |
| 11 | Pool sizing, timeouts, cleanup | PART | Pool 10+20 per process × 2 uvicorn workers + worker process, against a Render plan limit that hasn't been verified. statement/lock timeouts set. No restart/failover tests. |
| 12 | Transcript/turn/question/prediction/generation schema | PART/DEAD | Tables exist. Only `transcript_segments` and `answer_generations` (REST path) are written. `question_events`, `question_predictions`, `conversation_turns` are **never written**. No supersession FK, no `timestamptz`. |
| 13 | Candidate profiles/projects with provenance | PART/DEAD | Tables exist, but are not populated from resumes. `candidate_profiles` is only touched by privacy consent. No versions-per-fact or evidence links. |
| 14 | ai_token_usage / model registry auditable | PART | REST answers write usage with `generation_id`. WS path writes **no usage**. Cost is estimated. No ASR usage. `generation_id` is indexed but not unique (idempotency relies on app code). |
| 15 | WS handshake validation | PART | Origin (prod only, when header present), single-use ticket, JWT, ended-session reject. Gaps: S3, S4. Ticket GET+DEL isn't atomic. No entitlement check. Close code 4401 is sent before accept (browsers see 1006 / 403). |
| 16 | Event catalogue/envelope | PART/CONF | Envelope fields are added, but `protocol_version` is both `1` and `"2.0"`, there are both `event` and `type`, both `seq` and `sequence`, payload duplicated top-level. No schema validation on send. `websocket_events.py` schemas aren't enforced. No fixtures. |
| 17 | PCM framing, seq/timestamp checks, benchmark | PART/DEAD | Uplink is webm/opus. `AudioFrameValidator` only checks size; sequence/timestamp are never passed in. Not applied on the Speechmatics path. No chunk-size benchmark. |
| 18 | Bounded queues, slow-client policy | PART | `PriorityOutboundQueue(150)` with interim shedding, and a 2 s wait for critical frames (then **silently dropped**, which breaks final-answer semantics). No write deadline on `send_json`. Per-session dicts (`_session_sequences`, `_last_run_time`, `_last_transcript_time`) never cleaned up. |
| 19 | Provider-neutral ASR adapter | PART | `NormalizedTranscriptEvent` + `normalize_event` exist, but the WS loop still reads raw Deepgram fields. Speechmatics is a separate inline path (`audio_format:"file"` is questionable for streaming). |
| 20 | ASR failure behavior, gaps | PART | Backoff manager. Gap marker only goes into a status message, **not persisted**. A normal upstream close of Deepgram ends the session loop rather than reconnecting. |
| 21 | Durable raw ASR storage | PART | Raw + corrected + confidence + processor_version + timing on finals. Fire-and-forget task (failure only logged). Interim not stored (fine). No retention policy. |
| 22 | Correction pipeline with alternatives | PART | Vocab correction with confidence abstention. No phonetic ranking. Alternatives/reason not stored separately. |
| 23 | Golden corpus / WER | PART/DEAD | `transcript_corpus.py` isn't imported anywhere. No WER measurement. |
| 24 | Predictive question engine | PART | Heuristic `predict_from_interim`, 0.6 s debounce, ≥0.5 conf → `question.preview` only. **Doesn't trigger retrieval/generation.** No expected-value gating. |
| 25 | Question/generation version lifecycle | PART | Valkey INCR versions per question. Transitions aren't persisted (`question_events` unused). Versions reset if Valkey drops to the per-process fallback. |
| 26 | Provisional generation + cancellation propagation | PART | `is_provisional` path exists but **nothing triggers it**. Cancel uses task.cancel + version check per chunk. Retrieval isn't cancellable. |
| 27 | Exact-match promotion | MISS | `was_promoted`/`fingerprint` columns exist; no promotion logic. |
| 28 | Conversation state | PART | `context_orchestrator` + transcript cache. The transcript key grows unbounded (whole session concatenated). No versioned summary. Bug: `_process_pipeline` reads `Session.resume_content`/`knowledge_content`, which don't exist (AttributeError, swallowed). |
| 29 | Follow-up/pronoun resolution | PART | `resolved_question` in context_service (not deeply verified). No confidence/evidence stored. |
| 30 | Multi-label taxonomy | PART | Single `category`/`intent` from heuristics. No multi-label. |
| 31 | Experience vs knowledge vs reasoning | PART | `ResponseValidator.check_unsupported_first_person_claims` on REST only, not on the WS path. |
| 32 | Interview Intelligence governance | DEAD | `interview_intelligence.py` isn't imported. Consent lives only in cache (`rm:privacy:consent:*`), so it is lost without Valkey. |
| 33 | interview_experiences / patterns | MISS | No tables, no jobs. |
| 34 | RAG ingestion (S3, checksum, idempotent) | PART | Job ingests text. `object_storage.py` exists. Full document content travels inside the queue payload. No checksum/versioning wired. Idempotency is in-memory only. |
| 35 | pgvector embeddings | CONF | JSON text + Python cosine (§1). Dimensions/model not recorded per row. |
| 36 | Hybrid retrieval with ACL | PART | User filter is applied, but rows with `user_id IS NULL` are visible to all users (shared pool, no ACL scope). No rank fusion, no leakage tests. |
| 37 | Parallel retrieval under deadline | PART | `ParallelRetrievalOrchestrator` used in `context_service` (deadline behavior not verified). |
| 38 | Versioned tenant-scoped cache | DEAD | `set/get_versioned_evidence` aren't called anywhere. `session:`/`predictive:` state is always process-local. |
| 39 | Context assembly with fingerprint/manifest | PART | Prompt built from context dict. No fingerprint/manifest on the WS path. |
| 40 | Prompt policy | PART | `prompt_builder` exists (style not evaluated here). |
| 41 | Multi-provider common interface | DUP/DEAD | `llm_adapter.py` defines it; **`ai_service.py` is what runs**, using per-provider if/else branches. No client timeouts set (OpenAI SDK default ≈10 min). |
| 42 | Model router/registry | CONF/DEAD | `ModelRegistry` isn't used by live calls. Its `claude-opus-5-5` entry points to `claude-haiku-5-5` at haiku prices, while `ai_service` maps opus→opus. Fictional-looking IDs (`gpt-6.1-terra`, `gemini-3.8-flash-lite-tts`, `qwen3.8-27b`) need validation against provider model lists. Routing via `"candidate" in system_prompt` string sniffing. The DB registry table is unused. |
| 43 | Resilience (circuit breakers, no fixed order) | CONF | Live path uses a **fixed fallback chain** and a permanent process-wide `_gemini_disabled` flag. Breakers exist only in the unused registry. S8. |
| 44 | Per-chunk validation | PART | WS checks version per chunk. No relevance/shape/length checks. Late chunks are dropped by version, OK. |
| 45 | answer_generations persistence | PART | REST via `AnswerProvenanceService`. WS writes only `question_answers`. A provisional output is never recorded. |
| 46 | Redis key design | PART/CONF | Mixed namespaces (`transcript:`, `session:`, `gen_ver:`, `rm:session:…`). Not tenant-scoped. `_incr`+`expire` aren't atomic. Silent per-process fallback on any Redis error breaks the multi-worker guarantees. |
| 47 | Worker framework | PART/CONF | Custom list queue (not Celery/ARQ). `LMOVE` to processing list, **but no reaper**, so crashed jobs stay stuck forever. Retries go to an in-memory queue (lost on restart). DLQ is in-memory. The web service also consumes jobs. |
| 48 | Idempotent job handlers | PART | Dedup in-memory only. Privacy deletion returns `partial_error` instead of raising (no retry). |
| 49 | Deletion across stores | PART | Misses `ai_token_usage`, `question_events/predictions`, version keys, notifications/tickets, the `users` row, local prompt logs. No durable completion record. `usage_reconciliation` silently purges sessions after 90 days (retention hidden in a usage job). |
| 50 | Render topology | PART | Web + worker + kv + db in `render.yaml`. 2 uvicorn workers. `PYTHON_VERSION 3.12.0` vs Dockerfile 3.11 vs CLAUDE.md claims. Worker env lacks provider keys (needed for embeddings/summaries). `GROQ`, `SPEECHMATICS`, Google OAuth, `CORS_ORIGINS` aren't declared. |
| 51 | Render data services validated | MISS | Not verified (no access). `ipAllowList: []` on kv. No backup/restore evidence. |
| 52 | S3 abstraction | PART | `object_storage.py` (57 lines) exists. Signed URLs/lifecycle not verified. Not wired to uploads. |
| 53 | Security baseline | PART | CORS list OK. S1–S10. `/health/redis-e2e` is unauthenticated and writes keys. `/health` and `/ready` leak exception text and config. |
| 54 | CI/CD gates | PART | ruff (only syntax rules), **mypy and pip-audit are `|| true` (non-gating)**. No contract/integration tests, no Postgres in CI. No unpinned-dependency control (`requirements.txt` has no versions). |
| 55 | Draining & recovery | PART | `graceful_drain_websockets` runs in lifespan shutdown, i.e. after uvicorn has already closed sockets. It doesn't close upstream Deepgram sockets explicitly. Drain checkpoint is written but never read on reconnect. |
| 56 | Lease/epoch fencing | DEAD | `SessionFenceManager` is used only by the `/health/redis-e2e` self-test. |
| 57 | Tracing/OTel export | MISS | In-memory `telemetry.py`. No OTel SDK or exporter in requirements. |
| 58 | Metric catalogue | PART | A few in-memory metrics. Most of the catalogue is missing. |
| 59 | Structured redacted logs | PART | f-string logs. Content logging is gated by `ENABLE_PROMPT_LOGGING` (off), but `backend/logs/prompt_debug/*.json` with full prompts already exist locally. Middleware logs `tenant` from the header. |
| 60 | Quotas (user/tenant/session/IP, WS, audio) | MISS | Only two REST limits (S9). No WS, audio-duration or concurrency quotas. |
| 61 | Reliability matrix | PART | Postgres-down: WS persistence failures are only logged. Valkey-down: silently degrades to per-process memory (tickets fail across workers). |
| 62 | Unit/contract/integration tests | PART | 78 tests pass. Coverage is mostly REST/admin + some audio/ASR/RAG units. No Postgres/pgvector/Valkey/migration/tenant-isolation integration. |
| 63 | Race tests | MISS | None for provisional/revision/late cancel/reconnect/overlapping deploys. |
| 64 | Security tests | PART | Admin auth tests exist. None for S1–S5, token replay, oversized frames or XFF bypass. |
| 65 | Golden answer set | MISS | — |
| 66 | Performance benchmarks | MISS | `scratch/benchmark_latency.py` only. No recorded P95s. |
| 67 | Runbooks + drills | PART | `PRODUCTION_RUNBOOKS.md` (31 lines). It refers to a Valkey DLQ that doesn't exist (DLQ is in-memory). No drill evidence. |
| 68 | Staged cutover | MISS | Checklist only. Parity not demonstrated. |

**Totals (approx.):** IMPL 0 · PART 44 · DEAD/DUP 9 · CONF 7 · MISS 10. `CLAUDE.md §6` overstates several items: it describes the registry/adapter, fencing, drain recovery and WS auth as done or nearly done.

---

## 3. Target module layout (one deployable)

```
app/
  platform/      config, logging, telemetry, errors, db (engine/session), cache (valkey), queue      ← no domain imports
  identity/      token verification, OAuth, session tokens, principal resolution
  users/         profiles, plans/entitlements, admin roles
  interviews/    session aggregate + state machine, ownership policy, retention
  audio_gateway/ WS endpoint, handshake, framing/validation, outbound queue, ASR adapters (deepgram, speechmatics)
  transcript/    segments, normalization, correction, gap records
  conversation/  turns, topic/entity state, follow-up resolution, rolling summary
  questions/     prediction, classification, question/generation version lifecycle
  candidate/     profile facts, projects, provenance, evidence policy
  knowledge/     ingestion, chunks, embeddings, hybrid retrieval, ACL
  llm/           provider adapters, registry, router, breakers, prompt policy, context assembly
  answers/       generation orchestration, validation, promotion, persistence
  usage_audit/   token/ASR usage, cost, audit log
  jobs/          job handlers (ingest, embed, deletion, aggregation)
```
Dependency direction: `api/ws → application services → domain → platform`. Domains talk through interfaces in `*/ports.py`. `authorization.require(principal, action, resource)` lives in `identity` and is called from REST, WS, retrieval, cache key builders and job handlers alike.

---

## 4. Dependency-ordered implementation plan

**Phase 0 — Security hotfixes (days, no schema change)**
1. Remove or authenticate `/auth/sync-session` (S1). Replace with a one-time code bound to the authenticated web session, short TTL, kept in Valkey, consumed atomically.
2. Require auth on logout/force-logout/check-*; drop the hard-coded admin whitelist (S2).
3. Reject non-UUID and missing sessions at the ticket endpoint and the WS handshake. Remove or alias the `/ws/transcribe` and `/ws/deepgram` shared-id routes to per-session ids (S3, S4).
4. Whitelist `language` values (S5). Check Google `aud`/`azp` + `email_verified` (S6).
5. Replace `fallback_answer` with a structured `error{code:LLM_UNAVAILABLE,retryable:true}` event. Never persist it (S7). Stop failover once a token has been sent (S8).
6. Use Render's trusted client IP (last hop) and key the limiter on the authenticated user (S9). Stop reading `x-tenant-id` (S10).
7. ~~Make mypy/pip-audit gating. Pin dependencies. Add regression tests for S1–S10.~~ Done; see "Phase 0 status" under §0.

**Phase 1 — Schema reconciliation (needs prod read access)**
1. Dump prod `pg_dump --schema-only` + `alembic_version`. Restore a snapshot to staging.
2. Migration `0005_baseline_reconcile`: add the missing tables and columns with existence guards. `alembic stamp` where needed. Remove `create_all`/ALTERs from startup.
3. `0006`: convert LLD tables to `uuid` + `timestamptz`, add FKs to `sessions`, non-null `tenant_id`, composite uniques, indexes. Backfill and quarantine non-UUID rows. Test the downgrade on the snapshot.
4. `0007`: `vector(dim)` column + HNSW/GIN, then backfill from `embedding_json` in a job.
5. CI: Postgres+pgvector service, `alembic upgrade/downgrade` round-trip, autogenerate-diff must be empty.

**Phase 2 — Platform foundation:** typed Settings for everything (remove the `.env` scanner in prod), app factory, response/event envelope schemas + shared fixtures + TS types, OTel SDK + exporter, structured redacting logger, real queue (ARQ on Valkey after a compatibility test) with a lease reaper and a durable DLQ. Run job workers only in the worker process.

**Phase 3 — Live transport:** a single `/ws/v1/interviews/{id}`, validated envelope, PCM framing with seq/ts, write deadlines, a slow-client close policy that never drops finals, persisted gap records, reconnect-on-close, a drain hook on SIGTERM *before* uvicorn closes sockets, epoch fencing on reconnect.

**Phase 4 — LLM layer:** wire `llm_adapter` + one registry (DB-backed, validated IDs/prices) into all calls, set client timeouts, health-aware selection, a new generation_version on switch, usage on the WS path.

**Phase 5 — Intelligence:** persist question_events/predictions/turns, a promotion policy with fingerprints, versioned summary, multi-label classification, candidate facts from resumes with provenance, the validator on the WS path.

**Phase 6 — Retrieval & privacy:** ACL scopes (no `user_id IS NULL` shared pool without a scope), versioned evidence cache, durable consent, a deletion ledger covering every store, an explicit retention job.

**Phase 7 — Hardening & cutover:** race/security/golden/perf suites, quotas, backup-restore and outage drills with recorded evidence, staged traffic ramp.
