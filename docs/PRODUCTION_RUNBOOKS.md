# RoundMate AI — Production Runbooks & Staged Render Cutover (LLD v1.3 Items 67 & 68)

## 1. Deployment & Rollback Runbook
- **Blueprint:** `render.yaml` deploys `roundmate-backend` (Web, also runs background jobs in-process; no separate worker service, for cost), `roundmate-kv` (Key Value), and `roundmate-db` (PostgreSQL 16).
- **Deploy path:** push to `main` → GitHub Actions `backend-ci.yml` (ruff, mypy, Alembic on pgvector Postgres, pip-audit, pytest) → `deploy` job calls the Render deploy hook. `autoDeploy` is off; nothing deploys without green CI.
- **Pre-deploy:** Render runs `alembic upgrade head` (`preDeployCommand`). In production/staging the app no longer runs `create_all`; Alembic owns the schema. Migrations `0005`–`0007` are guarded (no-ops where objects already exist).
- **Rollback Procedure:**
  1. Trigger Render Dashboard rollback to previous known-good commit SHA (code only; schema changes in `0005`–`0007` are additive and backward compatible).
  2. `0005` downgrade is **refused on Postgres** (it would drop tables that pre-date it). `0006`/`0007` downgrades drop only the new columns. Restore from backup rather than downgrading past `0005`.
  3. On SIGTERM each web process first sends `SERVER_DRAINING` to live WebSocket clients (≤ ~2 s), refuses new sockets, then uvicorn drains for up to 25 s (`--timeout-graceful-shutdown 25`).

## 2. Database Backup & Restore Verification
- **Automated Snapshots:** Render Managed PostgreSQL daily automated backups + PITR.
- **Monthly Drill:** Restore snapshot to isolated staging DB, verify `pgvector` extension (`SELECT * FROM pg_extension WHERE extname='vector';`), and validate row counts across `users`, `sessions`, and `conversation_turns`.

## 3. Valkey (Key Value) Recovery & Degraded Mode
- **Failure Impact:** If Valkey becomes unreachable, `RedisCache` degrades to per-worker in-memory `_TTLLRUCache`; PostgreSQL remains authoritative for durable history.
- **Recovery:** Re-establish `REDIS_URL` private connection; active sessions increment `SessionFenceManager` epoch on client reconnect.

## 4. Provider Outage & Queue Replay
- **LLM 429 / 5xx:** `ModelRegistry` automatically isolates 429 cooldowns per `(provider, model)` and trips provider circuit breaker after 3 consecutive 5xx errors.
- **LLM routing:** answer streams fail over to the next healthy provider only **before** the first token; after that a failure is a retryable `LLM_STREAM_INTERRUPTED` error (never two models in one answer).
- **Background Queue Replay:** Dead-lettered jobs are kept in Valkey hash `rm:arq:dlq` (survives deploys) and in-process `_failed_jobs`. Inspect with `HGETALL rm:arq:dlq`; replay with `job_queue.replay_failed_job(job_id)`. Stored errors are exception type names only (no payload text).

## 5. Privacy Deletion Verification
- Enqueue `privacy_deletion` job with `tenant_id`, `user_id`, and `storage_key`.
- Confirm deletion across: (1) S3/R2 object storage, (2) `semantic_embeddings`, `source_provenance`, resumes/knowledge/JDs/mock interviews, sessions with their transcript blocks/segments, QAs, turns, `answer_generations`, `question_events`, `question_predictions`, notifications, (3) `ai_token_usage` de-identified (user/session cleared, cost kept), (4) Valkey session keys, login keys and WS quota counter.
- A failed deletion raises and is retried by the queue (it is never reported as done). Support tickets and email-keyed notifications are deleted via the account email (resolved server-side, never in the job payload).

## 6. Staged Render Cutover Checklist
1. Provision `roundmate-db` (PostgreSQL 16 + `pgvector`) & `roundmate-kv` in same region (`oregon`).
2. Configure secrets (`JWT_SECRET`, `DEEPGRAM_API_KEY`, LLM keys, `GOOGLE_ALLOWED_CLIENT_IDS`, `S3_BUCKET`). OTLP export is not implemented yet (`telemetry.py` is in-memory).
3. Deploy the Web Service (it runs background jobs in-process); verify `/health`, `/ready` and `/api/v1` OpenAPI schema.
4. Execute WebSocket ticket handshake, ASR audio, provisional-to-final promotion, and reconnect smoke tests before shifting 100% traffic.

## 7. Drill log
No backup-restore, outage or cutover drill has been executed and recorded yet. Record each drill here with date, operator, duration and result; until then items 67/68 remain open.
