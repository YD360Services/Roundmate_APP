from pydantic_settings import BaseSettings
from typing import List, Union
import json
import os
import logging

logger = logging.getLogger("roundmate.config")

class Settings(BaseSettings):
    # App Settings
    PROJECT_NAME: str = "Roundmate AI Backend"
    ENVIRONMENT: str = "local"  # local | test | staging | production
    API_V1_STR: str = "/api"
    WS_REQUIRE_AUTH: bool = False
    # Live-session quotas (LLD #60): concurrent sockets per user, hard cap on one socket's duration.
    WS_MAX_CONNECTIONS_PER_USER: int = 3
    WS_MAX_SESSION_SECONDS: int = 4 * 3600
    
    # Security
    JWT_SECRET: str = ""
    JWT_ISSUER: str = "roundmate-auth"
    JWT_AUDIENCE: str = "roundmate-api"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440  # 24 hours
    
    # Database Pool & Timeout Settings (LLD v1.3)
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_STATEMENT_TIMEOUT_MS: int = 15000
    DB_LOCK_TIMEOUT_MS: int = 5000
    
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
    
    # PayU Payment Gateway
    PAYU_KEY: str = ""
    PAYU_SALT: str = ""
    
    # Standard Production Real Model Identifiers
    GEMINI_MODEL: str = "gemini-3.8-flash-lite-tts"
    DEEPGRAM_MODEL: str = "nova-2"
    OPENAI_MODEL: str = "gpt-5.6-luna"
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    ANTHROPIC_MODEL: str = "claude-haiku-4-5-20251001"
    XAI_API_KEY: str = ""
    XAI_MODEL: str = "grok-3"
    
    # Admin & Security
    INITIAL_ADMIN_EMAILS: str = "kirankumar82054@gmail.com,omkarvenkat09@gmail.com,y.bhanuchandar360@gmail.com,omkarshendre999@gmail.com,admin@roundmate.ai"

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
            elif (self.ENVIRONMENT or "local").lower() in ("local", "test"):
                self.JWT_SECRET = "roundmate-local-dev-secret-do-not-use-in-prod"
        if not self.GEMINI_API_KEY:
            self.GEMINI_API_KEY = env.get("GEMINI_API_KEY") or env.get("GEMINI_KEY") or env.get("GOOGLE_API_KEY") or ""
        if not self.DEEPGRAM_API_KEY:
            self.DEEPGRAM_API_KEY = env.get("DEEPGRAM_API_KEY") or env.get("DEEPGRAM_KEY") or ""
        if not self.OPENAI_API_KEY:
            self.OPENAI_API_KEY = env.get("OPENAI_API_KEY") or env.get("OPEN_API_KEY") or env.get("OPENAI_KEY") or ""
        if not self.GROQ_API_KEY:
            self.GROQ_API_KEY = env.get("GROQ_API_KEY") or env.get("groq") or env.get("GROQ_KEY") or ""
        if not getattr(self, "XAI_API_KEY", ""):
            self.XAI_API_KEY = env.get("XAI_API_KEY") or env.get("GROK_API_KEY") or ""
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

    def validate_critical_config(self, fail_fast: bool = False) -> List[str]:
        """Validates critical configuration for production/staging deployments."""
        errors: List[str] = []
        env = (self.ENVIRONMENT or "local").lower()
        if env in ("production", "staging"):
            if not self.JWT_SECRET or self.JWT_SECRET.startswith("roundmate-jwt-secret"):
                errors.append("JWT_SECRET must be set to a strong non-default secret in production/staging.")
            if not self.DATABASE_URL:
                errors.append("DATABASE_URL must be configured in production/staging.")
        if fail_fast and errors:
            raise RuntimeError("Critical configuration validation failed: " + "; ".join(errors))
        return errors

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
