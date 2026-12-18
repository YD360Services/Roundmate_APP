# RoundMate AI — Production Runbooks & Staged Render Cutover (LLD v1.3 Items 67 & 68)

## 1. Deployment & Rollback Runbook
- **Blueprint:** `render.yaml` deploys `roundmate-backend` (Web, also runs background jobs in-process; no separate worker service, for cost), `roundmate-kv` (Key Value), and `roundmate-db` (PostgreSQL 16).
- **Deploy path:** push to `main` → GitHub Actions `backend-ci.yml` (ruff, mypy, Alembic on pgvector Postgres, pip-audit, pytest) → `deploy` job calls the Render deploy hook. `autoDeploy` is off; nothing deploys without green CI.
- **Migrations:** every web process runs `alembic upgrade head` at startup in production/staging (`app/db/auto_migrate.py`), under a Postgres advisory lock so workers take turns. Render's Pre-Deploy Command needs a paid instance, so it is not used. A failed migration stops startup and Render keeps the previous deploy live; check the deploy logs for `[Migrations]`. Turn off with `MIGRATE_ON_STARTUP=false` if a Pre-Deploy Command is set up later. In production/staging the app never runs `create_all`; Alembic owns the schema. Migrations `0005`–`0007` are guarded (no-ops where objects already exist).
- **Separate migration role (optional, recommended):** set `MIGRATION_DATABASE_URL` to the owner role and point `DATABASE_URL` at a role that can only read and write rows. As the owner, once:
  ```sql
  CREATE ROLE roundmate_app LOGIN PASSWORD '<generated>';
  GRANT USAGE ON SCHEMA public TO roundmate_app;
  GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO roundmate_app;
  GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO roundmate_app;
  ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO roundmate_app;
  ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO roundmate_app;
  ```
  Try it on staging first. Set `MIGRATION_DATABASE_URL` and deploy before switching `DATABASE_URL`.
- **After every deploy:** `python backend/scripts/smoke_prod.py` (read-only; exit 0 = all checks pass). Its `ready` check fails when `/ready` reports `schema.status: pending` (the database is behind this build's Alembic head): run `alembic upgrade head`.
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
2. Configure secrets (`JWT_SECRET`, `DEEPGRAM_API_KEY`, LLM keys, `GOOGLE_ALLOWED_CLIENT_IDS`, `S3_*`, optional `METRICS_SCRAPE_TOKEN` and `ALERT_WEBHOOK_URL`, `SPEECHMATICS_API_KEY` for mock-interview mic transcription) and `ENVIRONMENT=production`. Tracing (optional): `OTEL_EXPORTER_OTLP_ENDPOINT` (any OTLP/HTTP backend or collector; `/v1/traces` is appended), `OTEL_EXPORTER_OTLP_HEADERS` (`key=value,key2=value2`, e.g. the backend's API key header), `OTEL_SERVICE_NAME` (default `roundmate-backend`). Spans carry ids, timings, model names and counts only; export failures drop spans (counted in `trace.*` metrics), never slow requests.
3. Deploy the Web Service (it runs background jobs in-process); verify `/health`, `/ready` and `/api/v1` OpenAPI schema.
4. Run `backend/scripts/smoke_prod.py` (health, readiness, `/api/v1` schema, socket refusal, legacy routes closed, admin-only diagnostics). Then a signed-in live session on the web app (ticket handshake, ASR audio, reconnect) and `backend/scripts/eval_answers.py` for answer quality and first-token P95 before shifting 100% traffic.
5. Clients: web and desktop must already be on `/api/v1` + WS tickets (both are, since 2026-12-08); legacy fixed-id socket routes refuse with 4404.

## 7. Drill log
Record each drill with date, what was done, and the result.

| Date | Drill | Result |
|---|---|---|
| 2026-12-07 | Backup restore (section 2): restored a copy of prod and ran the read-only `restore_check.sql` on both | Identical: Alembic `0009`, pgvector 0.8.7, row counts equal in all 27 tables. |
| 2026-12-08 | Deploy gate (section 1): CI run #33 failed | Render did not deploy (no restart for 10+ min); runs #34/#35 passed and deployed. |
| 2026-12-08 | Production mode cutover (section 6): `ENVIRONMENT=production` set after the web app moved to WS tickets | `smoke_prod.py` 8/8 pass; live transcription verified with a ticket before the switch. |
| pending | Provider outage (section 4): block one LLM provider key on staging, confirm failover before first token | Not run. |
| pending | Valkey loss (section 3): restart Key Value during a live session, confirm the session continues | Not run. |
| pending | Deploy drain (section 1): deploy during a live session, confirm `SERVER_DRAINING` → reconnect → `session.resumed` | Not run. |
