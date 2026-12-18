from pydantic_settings import BaseSettings
from typing import List, Tuple, Union
import json
import os
import secrets
import logging

logger = logging.getLogger("roundmate.config")

def is_public_host(url: str) -> bool:
    """True when a service URL names an internet host (db.example.com). Render's internal names have no dot, and
    localhost and IP addresses are treated as private."""
    import ipaddress
    from urllib.parse import urlsplit
    try:
        host = urlsplit(url or "").hostname or ""
    except ValueError:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return "." in host and not host.endswith((".internal", ".local", ".localhost"))


class Settings(BaseSettings):
    # App Settings
    PROJECT_NAME: str = "Roundmate AI Backend"
    ENVIRONMENT: str = "local"  # local | test | staging | production
    API_V1_STR: str = "/api"
    WS_REQUIRE_AUTH: bool = False
    # Live-session quotas (LLD #60): concurrent sockets per user, hard cap on one socket's duration.
    WS_MAX_CONNECTIONS_PER_USER: int = 3
    WS_MAX_SESSION_SECONDS: int = 4 * 3600
    # A live session with no transcript, answer or change for this long is ended (services/session_cleanup),
    # even while a socket is still open (a stuck client). Paused sessions are left alone.
    SESSION_INACTIVE_END_MINUTES: float = 10.0
    # Slow-client policy (LLD #18): one socket write may take at most this long before the client is
    # disconnected with 1013 (reconnect and resync) instead of silently losing answer frames.
    WS_WRITE_DEADLINE_S: float = 5.0
    # Provisional answers (LLD #24/#26/#27). On for everyone: the answer starts while the interviewer is still
    # speaking. Each one is an extra LLM call, spent only when a prediction is confident; it becomes the final
    # answer only on an exact fingerprint match. Set PROVISIONAL_ANSWERS_ENABLED=false in the env to turn it off.
    PROVISIONAL_ANSWERS_ENABLED: bool = True
    # Rules-based model router (app/routing). On by default; SMART_ROUTING_ENABLED=false in the env = the old fixed
    # failover order. Cold start (no samples yet) keeps the static order, so it only reorders once it has measured.
    SMART_ROUTING_ENABLED: bool = True
    # R7 phase 4: race the first backup when a live answer's primary has no token by the hedge time (needs smart
    # routing). Costs a second provider call on slow answers only; nothing from the loser is ever shown.
    LLM_HEDGING_ENABLED: bool = True
    # Auto mode (no model picked): live answers draw their model at random among the healthy models scoring within
    # this share of the best score (0.20 = 20%), weighted toward the best. Scoring is quality-first, so this pool is
    # the top-quality models that answer in time. 0 = always the top-scored model.
    ROUTING_VARIATION_MARGIN: float = 0.20
    # Routing target design (Intelligence Routing LLD Part B). Each is a kill switch for one target item.
    ROUTING_QUALITY_SOURCE: str = "measured"      # B.3: "measured" = eval scores when present; "prior" = tiers only
    ROUTING_QUESTION_AWARE: bool = True           # B.4: quality per question type, longer speed budget for hard ones
    ROUTING_ONLINE_QUALITY: bool = True           # B.5: live-answer signals nudge quality by at most +-0.05
    ROUTING_SHARED_STATE: bool = True             # B.7: share speed numbers and cooldowns between instances
    ROUTING_SYNC_INTERVAL_S: float = 5.0          # B.7: how often instances exchange them (Valkey)
    ROUTING_STICKY_PER_QUESTION: bool = True      # B.9: final answer reuses the provisional answer's model
    ROUTING_STICKY_TTL_S: int = 600               # B.9: how long that choice is remembered
    ROUTING_CANARY_PERCENT: float = 0.0           # B.12: share of sessions (0..100) on the canary policy
    ROUTING_CANARY_WEIGHTS: str = ""              # B.12: JSON weight overrides, e.g. {"w_quality": 4.0}
    # A question asked again in the same session goes to the model with its earlier answer and an instruction to
    # improve on it. The earlier answer is kept in Valkey (session + normalized question) this many seconds. 0 = off.
    REPEAT_ANSWER_TTL_S: int = 14400
    # How much of the interview transcript (the most recent end, in characters) goes into each answer's prompt.
    LIVE_TRANSCRIPT_CHARS: int = 3000
    # R7 phase 3: answer paths route by an explicit task (live_answer / live_provisional / screenshot) through
    # app/pipeline/answer.py instead of guessing the task from prompt words.
    ANSWER_PIPELINE_V2: bool = True
    # R7 phase 2: server-side mock-interview state machine endpoints (/mock-interview/sessions/...).
    MOCK_STATE_MACHINE_ENABLED: bool = True
    # Document parsing (PDF/DOCX) runs in a separate low-priority process so it never holds the live API's GIL.
    # "thread" restores the old in-thread parsing (app.services.cpu_pool).
    # R3: "structured" = normalise + heading-aware token chunks with parents and dedupe (app/services/chunking.py);
    # "legacy" = the old 600-character paragraph packing. Changing it re-indexes documents on their next ingest.
    RAG_CHUNKER: str = "structured"
    # R4 reranking of hybrid candidates (app/services/reranking.py): "none" | "fusion" | "cross-encoder".
    # "fusion" measured better than plain RRF (eval: hybrid MRR 0.95 -> 1.00 with Gemini embeddings) at ~3 ms.
    RAG_RERANKER: str = "fusion"
    RAG_RERANK_CANDIDATES: int = 20
    # Keep candidates scoring >= this x the best. 0 = no threshold. 0.6 measured: context precision 0.25 -> 0.89
    # (1.4 chunks instead of 5) but Recall@5 0.98 -> 0.91, so it is off until answer quality is judged with it on.
    RAG_RERANK_MIN_RELATIVE: float = 0.0
    RAG_RERANK_MODEL_DIR: str = ""            # cross-encoder: folder with model.onnx + tokenizer.json
    # R5 context assembly: candidates retrieved per answer, and the token budget for the retrieved block.
    RAG_CONTEXT_CANDIDATES: int = 5
    RAG_CONTEXT_TOKENS: int = 500
    RAG_CONTEXT_MIN_PRIORITY: float = 0.6     # drop retrieved chunks below this x the best one's priority
    # R6 public sources: comma-separated hosts an admin approved (subdomains included). Empty = fetching disabled.
    PUBLIC_SOURCE_ALLOWLIST: str = ""
    # R8: when the rules can't tell a document's type, ask the LLM once in the ingestion job (never live).
    DOC_PROFILE_LLM_FALLBACK: bool = True
    # R9: fastText language-id model (relative paths are from backend/). Missing file -> rules detector.
    LANGID_MODEL_PATH: str = ".models/fasttext/lid.176.ftz"
    # R9: Presidio person-name redaction for text entering the shared pool (CPU child process, never live).
    PII_NAME_DETECTION: bool = True
    # Free container memory needed before the name check runs: cold = the CPU child must load spaCy first.
    PII_NER_COLD_FREE_MB: int = 250
    PII_NER_WARM_FREE_MB: int = 80
    PUBLIC_FETCH_MIN_INTERVAL_S: float = 5.0  # at most one request per host per this many seconds
    DOCUMENT_PARSE_ISOLATION: str = "process"
    # Background jobs in the web service (default; no extra Render cost). Set false on the web service when a
    # separate worker service runs backend/worker.py, so ingestion never shares the web instance's CPU/RAM.
    # Ignored (jobs stay in the web process) when REDIS_URL is unset, because the in-memory queue can't be shared.
    RUN_JOBS_IN_WEB: bool = True
    PROVISIONAL_MIN_CONFIDENCE: float = 0.75
    PROVISIONAL_DEBOUNCE_S: float = 1.5
    PROVISIONAL_PROMOTION_WAIT_S: float = 15.0
    # promote_only requests (web app, #27): how long to wait for a still-streaming provisional before the
    # client falls back to its own REST answer.
    PROVISIONAL_PROMOTE_ONLY_WAIT_S: float = 3.0
    WS_MAX_ANSWER_CHARS: int = 6000  # LLD #31: hard cap on one streamed answer (~1500 tokens)
    # LLD #28: the cached whole-session transcript keeps only its most recent N characters (durable
    # history is in transcript_segments; prompts never need the whole session).
    TRANSCRIPT_CACHE_MAX_CHARS: int = 16000
    # LLD #39: estimated-token budget for the assembled context (resume/JD/notes/history/transcript).
    CONTEXT_TOKEN_BUDGET: int = 6000
    # Entitlements (option A): server-side token balance + live-session metering.
    # "off" | "shadow" (meter + log, never block) | "enforce" (refuse/close when out of tokens).
    # "enforce" since 2026-12-18: purchases (PayU confirm) and admin edits credit the server balance, and the web app
    # mirrors /billing/me once enforced (desktop gets it from the web sync). Set "shadow" in the env to stop blocking.
    ENTITLEMENT_MODE: str = "enforce"
    LIVE_TOKEN_BLOCK_MINUTES: int = 30
    LIVE_TOKEN_BLOCK_COST: float = 0.5
    # A block after the first is charged only once the session runs this many seconds past the
    # half-hour mark, so a 60:30 meeting is 1 token, not 1.5.
    LIVE_TOKEN_GRACE_SECONDS: int = 60
    # AI answers without a live session (resume analysis, end-of-session summary) for users who are not unlimited.
    FREE_SESSIONLESS_ANSWERS_PER_DAY: int = 5
    # Mock interviews per UTC day for users who are not unlimited (subscription/admin).
    FREE_MOCK_INTERVIEWS_PER_DAY: int = 1
    PAYU_VERIFY_URL: str = "https://info.payu.in/merchant/postservice.php?form=2"
    
    # Security
    JWT_SECRET: str = ""
    JWT_ISSUER: str = "roundmate-auth"
    JWT_AUDIENCE: str = "roundmate-api"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440  # 24 hours
    
    # Database Pool & Timeout Settings (LLD v1.3)
    # Sized for Render Postgres max_connections = 103 (100 usable; measured 2026-12-07). Each Uvicorn
    # worker holds up to POOL_SIZE + MAX_OVERFLOW = 20 connections: 2 workers = 40 per instance, and
    # 80 while a deploy runs the old and new instance side by side, leaving ~20 for migrations,
    # psql and the platform. (The old 10 + 20 reached 120 during a deploy and could exhaust the DB.)
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 10
    DB_STATEMENT_TIMEOUT_MS: int = 15000
    DB_LOCK_TIMEOUT_MS: int = 5000
    # A transaction left open and unused this long is closed by the database, so a stuck request can't hold
    # row locks and a pool slot forever. Far longer than any answer stream.
    DB_IDLE_TRANSACTION_TIMEOUT_MS: int = 600000
    
    # CORS Origins (Explicit domains allowed)
    CORS_ORIGINS: Union[str, List[str]] = [
        "https://roundmateai.com",
        "https://www.roundmateai.com",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000"
    ]
    
    # External APIs
    GEMINI_API_KEY: str = ""
    DEEPGRAM_API_KEY: str = ""
    OPENAI_API_KEY: str = ""
    GROQ_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    SPEECHMATICS_API_KEY: str = ""
    USE_SPEECHMATICS: bool = False
    SPEECHMATICS_RT_URL: str = "wss://eu.rt.speechmatics.com/v2"
    # Mock interview mic transcription (/ws/mock/transcribe) uses Speechmatics; seconds per connection.
    MOCK_ASR_MAX_SECONDS: int = 1800
    # Uploads (LLD #34): image-only pages / picture resumes are read by the vision model (the image goes to that
    # provider, like a screenshot). Off = such pages are reported as unread instead.
    # Largest resume / knowledge upload accepted (bytes); bigger files get 413.
    MAX_UPLOAD_BYTES: int = 15 * 1024 * 1024
    DOCUMENT_OCR_ENABLED: bool = True
    DOCUMENT_OCR_MODEL: str = ""
    # Knowledge documents: diagrams, charts and screenshots (incl. vector-drawn PDF figures) are described by the
    # same vision model, at most 10 per file. Resumes are never described (only image-only pages are OCR'd).
    DOCUMENT_DESCRIBE_FIGURES: bool = True
    # Run `alembic upgrade head` at startup in production/staging (app/db/auto_migrate.py).
    MIGRATE_ON_STARTUP: bool = True
    # Optional second connection string used only for migrations. Set it (the owner role) and point DATABASE_URL at a
    # role that can read and write rows but not change the schema. Empty = migrations use DATABASE_URL.
    MIGRATION_DATABASE_URL: str = ""
    # Issue #69: separate interviewer voices on speaker-audio sockets (Interviewer, Interviewer 2, ...).
    ASR_DIARIZE: bool = True
    
    # PayU Payment Gateway
    PAYU_KEY: str = ""
    PAYU_SALT: str = ""

    # Payment receipts by email (services/receipt_email.py), sent through Resend. Unset key = receipts off.
    # The From domain must be verified in Resend (SPF/DKIM records on roundmateai.com).
    RESEND_API_KEY: str = ""
    RECEIPT_EMAIL_FROM: str = "RoundMate AI <no-reply@roundmateai.com>"
    RECEIPT_REPLY_TO: str = "support@roundmateai.com"
    # Sign-up confirmation and password-reset codes (services/auth_email.py), also sent through Resend.
    AUTH_EMAIL_FROM: str = "RoundMate AI <no-reply@roundmateai.com>"
    # Firebase service-account key (the JSON text). Lets the backend mark an email confirmed / set a new password
    # after a right code (services/firebase_admin_api.py). Secret: Render env var only. Unset = codes can't finish.
    FIREBASE_SERVICE_ACCOUNT_JSON: str = ""
    
    # Standard Production Real Model Identifiers
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    # Price per streamed ASR minute for ai_token_usage rows. 0 = not priced (set it on Render).
    ASR_COST_PER_MINUTE_USD: float = 0.0
    DEEPGRAM_MODEL: str = "nova-3"  # default streaming ASR model (LLD: Nova-3)
    OPENAI_MODEL: str = "gpt-6-luna"
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    ANTHROPIC_MODEL: str = "claude-haiku-5-5"
    
    # Admin & Security
    # Comma-separated admin emails. Set on Render (no personal emails in source). The admin_emails
    # table is the other source of admins.
    # Second sign-in step for admins (core/two_step.py). Set the key first (32+ random characters, a secret, kept only
    # on Render), let every admin set up an authenticator, then switch it on.
    ADMIN_TWO_STEP_REQUIRED: bool = False
    ADMIN_TWO_STEP_KEY: str = ""
    ADMIN_TWO_STEP_HOURS: int = 12
    INITIAL_ADMIN_EMAILS: str = ""

    # Shared secret for unattended platform-health writes (tools/stealth-verify). Empty = disabled.
    # Generate with: python -c "import secrets; print(secrets.token_urlsafe(48))"
    PLATFORM_HEALTH_AUTOMATION_KEY: str = ""

    # Google sign-in: OAuth client IDs whose access tokens may sign in (comma-separated). Include the
    # Firebase web client ID and GOOGLE_CLIENT_ID. Empty = audience not verified (warned in prod/staging).
    GOOGLE_ALLOWED_CLIENT_IDS: str = ""

    # Number of trusted reverse proxies in front of the app that append to X-Forwarded-For.
    # Render's edge adds one hop, so the client IP is the entry that hop appended (counted from the right).
    TRUSTED_PROXY_HOPS: int = 1

    # Database
    DATABASE_URL: str = ""

    # "json" (structured, default in production/staging) or "text".
    LOG_FORMAT: str = ""

    # Everything below used to be read with os.getenv() at import time in individual modules (LLD #4).
    ENABLE_PROMPT_LOGGING: bool = False
    REDIS_URL: str = ""
    # LLD #57: OTLP/HTTP trace export, off when empty. e.g. https://otlp-gateway-<region>.grafana.net/otlp,
    # https://api.honeycomb.io, or an OTel Collector at http://collector:4318. Headers: "k=v,k2=v2" (secret).
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""
    OTEL_EXPORTER_OTLP_HEADERS: str = ""
    OTEL_SERVICE_NAME: str = "roundmate-backend"
    S3_BUCKET: str = ""
    S3_ENDPOINT_URL: str = ""          # e.g. https://<account>.r2.cloudflarestorage.com; empty = AWS S3
    S3_REGION: str = "auto"            # "auto" for R2; the bucket's region for AWS
    S3_ACCESS_KEY_ID: str = ""         # secret: set on Render only
    S3_SECRET_ACCESS_KEY: str = ""     # secret: set on Render only
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_OAUTH_REDIRECT_URI: str = "http://localhost:8000/api/auth/google/callback"
    FRONTEND_URL: str = "http://localhost:5173"
    OAUTH_ALLOWED_ORIGINS: str = ""  # extra frontends allowed to receive the signed login token
    # Firebase Authentication project whose ID tokens /auth/firebase accepts (Google, GitHub, Microsoft, email +
    # password). The project ID is public (it is in the web app's Firebase config), not a secret.
    FIREBASE_PROJECT_ID: str = "roundmate-ai"

    # Provider SDK limits for every LLM call (LLD #41): read timeout per request and retry cap.
    # LLD #58. Both are secrets; empty = off. METRICS_SCRAPE_TOKEN enables GET /metrics (Bearer token, for a
    # Prometheus-style scraper); ALERT_WEBHOOK_URL receives dependency degraded/recovered alerts.
    METRICS_SCRAPE_TOKEN: str = ""
    ALERT_WEBHOOK_URL: str = ""
    # Alert once when estimated AI cost passes this many US dollars within an hour. 0 = off.
    AI_SPEND_ALERT_USD_PER_HOUR: float = 10.0
    LLM_REQUEST_TIMEOUT_S: float = 30.0
    LLM_MAX_RETRIES: int = 1

    # Per-login session token lifetime (sliding; refreshed while the user is active). LLD #6.
    SESSION_TOKEN_TTL_DAYS: int = 30
    # Server-side inactivity limit on the session token: no authenticated request (and no open live-session
    # WebSocket) for this long signs the token out. The web and desktop clients use the same 30 minutes for
    # their own idle timers. 0 turns server-side idle enforcement off. The grace absorbs the clients'
    # once-a-minute activity pings, so the server never times out before the client warns.
    SESSION_IDLE_TIMEOUT_MINUTES: int = 30
    SESSION_IDLE_GRACE_SECONDS: int = 120
    # Transcripts of ended sessions are deleted after this many days (0 = keep). LLD #21.
    TRANSCRIPT_RETENTION_DAYS: int = 90

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = False
        extra = "ignore"  # Ignore unknown fields

    def __init__(self, **values):
        super().__init__(**values)
        
        # Check OS environment variables first
        env = os.environ
        if not self.JWT_SECRET:
            env_jwt = env.get("JWT_SECRET") or env.get("SECRET_KEY")
            if env_jwt:
                self.JWT_SECRET = env_jwt
        if not self.GEMINI_API_KEY:
            self.GEMINI_API_KEY = env.get("GEMINI_API_KEY") or env.get("GEMINI_KEY") or env.get("GOOGLE_API_KEY") or ""
        if not self.DEEPGRAM_API_KEY:
            self.DEEPGRAM_API_KEY = env.get("DEEPGRAM_API_KEY") or env.get("DEEPGRAM_KEY") or ""
        if not self.OPENAI_API_KEY:
            self.OPENAI_API_KEY = env.get("OPENAI_API_KEY") or env.get("OPEN_API_KEY") or env.get("OPENAI_KEY") or ""
        if not self.GROQ_API_KEY:
            self.GROQ_API_KEY = env.get("GROQ_API_KEY") or env.get("groq") or env.get("GROQ_KEY") or ""
        if not self.ANTHROPIC_API_KEY:
            self.ANTHROPIC_API_KEY = env.get("ANTHROPIC_API_KEY") or env.get("CLAUDE_API_KEY") or ""
        if not self.SPEECHMATICS_API_KEY:
            self.SPEECHMATICS_API_KEY = env.get("SPEECHMATICS_API_KEY") or env.get("speechmatics_key") or ""
        if not self.PAYU_KEY:
            self.PAYU_KEY = env.get("PAYU_KEY") or env.get("PAYU_MERCHANT_KEY") or ""
        if not self.PAYU_SALT:
            self.PAYU_SALT = env.get("PAYU_SALT") or env.get("PAYU_MERCHANT_SALT") or ""
                
        # Production/staging: platform env vars (Render) are the only source. Never read stray .env files
        # from the server's filesystem (LLD #4: typed config, no hidden sources).
        if (self.ENVIRONMENT or "local").lower() in ("production", "staging"):
            # Sockets always need a login here, whatever the env says (websockets._anonymous_ws_allowed already
            # refuses anonymous sockets outside local/test; this keeps the setting and the startup log truthful).
            self.WS_REQUIRE_AUTH = True
            return

        # Candidate .env search paths (prioritize Round-Mate-AI.env when present)
        paths = [
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "Round-Mate-AI.env"),
            "Round-Mate-AI.env",
            "../Round-Mate-AI.env",
            os.path.join(os.path.dirname(__file__), "..", "..", ".env"),
            os.path.join(os.path.dirname(__file__), "..", ".env"),
            os.path.join(os.path.dirname(__file__), ".env"),
            ".env",
            "backend/.env",
            "../backend/.env",
            "../.env"
        ]
        
        for p in paths:
            if os.path.exists(p):
                for enc in ("utf-8", "utf-8-sig", "utf-16", "cp1252"):
                    try:
                        with open(p, "r", encoding=enc) as f:
                            for line in f:
                                line = line.strip()
                                if line and not line.startswith("#") and "=" in line:
                                    parts = line.split("=", 1)
                                    k = parts[0].strip()
                                    v = parts[1].strip().strip("'\"")
                                    if not v:
                                        continue
                                    if k in ("JWT_SECRET", "SECRET_KEY") and (not self.JWT_SECRET or self.JWT_SECRET.startswith("roundmate-jwt")):
                                        self.JWT_SECRET = v
                                    elif k in ("GEMINI_API_KEY", "GEMINI_KEY", "GOOGLE_API_KEY") and not self.GEMINI_API_KEY:
                                        self.GEMINI_API_KEY = v
                                    elif k in ("DEEPGRAM_API_KEY", "DEEPGRAM_KEY") and not self.DEEPGRAM_API_KEY:
                                        self.DEEPGRAM_API_KEY = v
                                    elif k in ("OPENAI_API_KEY", "OPEN_API_KEY", "OPENAI_KEY") and not self.OPENAI_API_KEY:
                                        self.OPENAI_API_KEY = v
                                    elif k in ("GROQ_API_KEY", "groq", "GROQ_KEY") and not self.GROQ_API_KEY:
                                        self.GROQ_API_KEY = v
                                    elif k in ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY") and not self.ANTHROPIC_API_KEY:
                                        self.ANTHROPIC_API_KEY = v
                                    elif k in ("SPEECHMATICS_API_KEY", "speechmatics_key") and not self.SPEECHMATICS_API_KEY:
                                        self.SPEECHMATICS_API_KEY = v
                                    elif k in ("PAYU_KEY", "PAYU_MERCHANT_KEY") and not self.PAYU_KEY:
                                        self.PAYU_KEY = v
                                    elif k in ("PAYU_SALT", "PAYU_MERCHANT_SALT") and not self.PAYU_SALT:
                                        self.PAYU_SALT = v
                                    elif k == "DATABASE_URL" and not self.DATABASE_URL:
                                        self.DATABASE_URL = v
                                    elif k == "USE_SPEECHMATICS":
                                        self.USE_SPEECHMATICS = v.lower() in ("true", "1", "yes")
                    except Exception:
                        continue

        if not self.JWT_SECRET and (self.ENVIRONMENT or "local").lower() in ("local", "test"):
            # Random per process, never a value from source: if a deployed service ever runs without
            # ENVIRONMENT set (it defaults to "local"), nobody can forge tokens with a known secret.
            # Tokens signed locally simply stop working after a restart; set JWT_SECRET to keep them.
            self.JWT_SECRET = secrets.token_urlsafe(48)

    def get_cors_origins(self) -> List[str]:
        if isinstance(self.CORS_ORIGINS, list):
            return self.CORS_ORIGINS
        try:
            return json.loads(self.CORS_ORIGINS)
        except Exception:
            return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]

    def google_allowed_client_ids(self) -> set:
        ids = {c.strip() for c in (self.GOOGLE_ALLOWED_CLIENT_IDS or "").split(",") if c.strip()}
        return ids

    @staticmethod
    def _redact(value: str) -> str:
        if not value:
            return "<unset>"
        if len(value) <= 6:
            return "***"
        return f"***{value[-4:]}"

    def config_problems(self) -> Tuple[List[str], List[str]]:
        """(fatal, warnings) for production/staging. Fatal: missing or known-placeholder JWT secret,
        no DATABASE_URL. Warnings are advice and must never mark the service down (startup or /ready)."""
        fatal: List[str] = []
        warnings: List[str] = []
        env = (self.ENVIRONMENT or "local").lower()
        if env in ("production", "staging"):
            if (not self.JWT_SECRET or self.JWT_SECRET.startswith("roundmate-jwt-secret")
                    or self.JWT_SECRET.startswith("roundmate-local-dev-secret")):
                fatal.append("JWT_SECRET must be set to a strong non-default secret in production/staging.")
            elif len(self.JWT_SECRET) < 32:
                warnings.append("JWT_SECRET is shorter than 32 characters; replace it with a longer random value.")
            if not self.DATABASE_URL:
                fatal.append("DATABASE_URL must be configured in production/staging.")
            if self.ADMIN_TWO_STEP_REQUIRED and len((self.ADMIN_TWO_STEP_KEY or "").strip()) < 32:
                warnings.append("ADMIN_TWO_STEP_REQUIRED is on but ADMIN_TWO_STEP_KEY is missing or shorter than 32 "
                                "characters; no admin can pass the second step.")
            if self.S3_ENDPOINT_URL and not self.S3_ENDPOINT_URL.strip().lower().startswith("https://"):
                warnings.append("S3_ENDPOINT_URL is not https; original uploads are not being stored.")
            if self.REDIS_URL.startswith("redis://") and is_public_host(self.REDIS_URL):
                warnings.append("REDIS_URL reaches the cache over the internet without encryption; use rediss://.")
            if not (self.INITIAL_ADMIN_EMAILS or "").strip():
                # Not fatal: admins can also come from the admin_emails table.
                warnings.append("INITIAL_ADMIN_EMAILS is empty; only admin_emails table rows grant admin.")
        return fatal, warnings

    def validate_critical_config(self, fail_fast: bool = False) -> List[str]:
        """Validates critical configuration for production/staging deployments.
        Returns every problem found. With fail_fast, only the fatal ones stop startup; the rest are
        logged as warnings, so a check meant as advice can never take a running service down."""
        fatal, warnings = self.config_problems()
        for w in warnings:
            logger.warning(w)
        if fail_fast and fatal:
            raise RuntimeError("Critical configuration validation failed: " + "; ".join(fatal))
        return fatal + warnings

    def redacted_summary(self) -> dict:
        """Returns a safe configuration summary with all secrets redacted."""
        return {
            "project_name": self.PROJECT_NAME,
            "environment": self.ENVIRONMENT,
            "api_prefix": self.API_V1_STR,
            "ws_require_auth": self.WS_REQUIRE_AUTH,
            "jwt_secret": self._redact(self.JWT_SECRET),
            "database_url": self._redact(self.DATABASE_URL),
            "gemini_api_key": self._redact(self.GEMINI_API_KEY),
            "deepgram_api_key": self._redact(self.DEEPGRAM_API_KEY),
            "openai_api_key": self._redact(self.OPENAI_API_KEY),
            "anthropic_api_key": self._redact(self.ANTHROPIC_API_KEY),
            "groq_api_key": self._redact(self.GROQ_API_KEY),
            "db_pool_size": self.DB_POOL_SIZE,
            "db_statement_timeout_ms": self.DB_STATEMENT_TIMEOUT_MS,
        }

settings = Settings()
