import uuid
from datetime import datetime
from typing import List, Optional
from sqlalchemy import UniqueConstraint, String, Boolean, ForeignKey, Text, Integer, CHAR, TypeDecorator, Float, LargeBinary, Index, BigInteger
from sqlalchemy import event, false as sa_false
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID
from app.db.database import Base
from app.db.types import UTCDateTime, UUIDStr

class GUID(TypeDecorator):
    """Platform-independent GUID type.
    Uses PostgreSQL's UUID type, otherwise uses CHAR(36).
    """
    impl = CHAR(36)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == 'postgresql':
            return dialect.type_descriptor(UUID(as_uuid=True))
        else:
            return dialect.type_descriptor(CHAR(36))

    def process_bind_param(self, value, dialect):
        if value is None:
            return value
        elif dialect.name == 'postgresql':
            return value
        else:
            if isinstance(value, uuid.UUID):
                return str(value)
            try:
                return str(uuid.UUID(str(value)))
            except Exception:
                return str(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return value
        if isinstance(value, uuid.UUID):
            return value
        try:
            return uuid.UUID(str(value))
        except Exception:
            return value

class User(Base):
    __tablename__ = "users"
    
    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    plan: Mapped[str] = mapped_column(String(50), default="Free")
    active_session_token: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # sha256 hash (app/core/session_tokens.py)
    active_session_expires_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    # Last authenticated activity on the session token; drives the idle timeout (migration 0015).
    active_session_last_seen_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    # Entitlements (option A): server-side source of truth; every change is in token_ledger.
    tokens_balance: Mapped[float] = mapped_column(Float, default=0.0, server_default="0", nullable=False)
    tokens_used: Mapped[float] = mapped_column(Float, default=0.0, server_default="0", nullable=False)
    subscription_plan: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # weekly|monthly|yearly|lifetime
    subscription_expires_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    active_device_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    last_active_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    # Default model for new sessions on every device: 'auto' or a model_catalog alias (migration 0022).
    default_model: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    sessions: Mapped[List["Session"]] = relationship("Session", back_populates="user", cascade="all, delete-orphan")
    resumes: Mapped[List["Resume"]] = relationship("Resume", back_populates="user", cascade="all, delete-orphan")
    knowledge_documents: Mapped[List["KnowledgeDocument"]] = relationship("KnowledgeDocument", back_populates="user", cascade="all, delete-orphan")
    job_descriptions: Mapped[List["JobDescription"]] = relationship("JobDescription", back_populates="user", cascade="all, delete-orphan")
    mock_interviews: Mapped[List["MockInterview"]] = relationship("MockInterview", back_populates="user", cascade="all, delete-orphan")


class JobDescription(Base):
    __tablename__ = "job_descriptions"
    
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role_name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user: Mapped[Optional["User"]] = relationship("User", back_populates="job_descriptions")
    sessions: Mapped[List["Session"]] = relationship("Session", back_populates="job_description")


class Session(Base):
    __tablename__ = "sessions"
    
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    session_name: Mapped[str] = mapped_column(String(255), nullable=False)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role_name: Mapped[str] = mapped_column(String(255), nullable=False)
    job_description_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("job_descriptions.id", ondelete="SET NULL"), nullable=True)
    language: Mapped[str] = mapped_column(String(100), default="English")
    audio_source: Mapped[str] = mapped_column(String(100), default="browser_tab_audio")
    status: Mapped[str] = mapped_column(String(50), default="active")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


    user: Mapped[Optional["User"]] = relationship("User", back_populates="sessions")
    job_description: Mapped[Optional["JobDescription"]] = relationship("JobDescription", back_populates="sessions")
    transcript_blocks: Mapped[List["TranscriptBlock"]] = relationship("TranscriptBlock", back_populates="session", cascade="all, delete-orphan")
    question_answers: Mapped[List["QuestionAnswer"]] = relationship("QuestionAnswer", back_populates="session", cascade="all, delete-orphan")

    @property
    def ai_usage(self) -> int:
        if "question_answers" in self.__dict__:
            return len(self.question_answers) if self.question_answers else 0
        return 0



class TranscriptBlock(Base):
    __tablename__ = "transcript_blocks"
    
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False)
    speaker: Mapped[str] = mapped_column(String(100), nullable=False)  # 'interviewer', 'you', 'system', 'full_session'
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(100), default="browser_audio")  # 'browser_audio', 'system_audio', 'mixed_audio', 'manual', 'session_end_flush'
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)

    session: Mapped["Session"] = relationship("Session", back_populates="transcript_blocks")


class QuestionAnswer(Base):
    __tablename__ = "question_answers"
    
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    source_type: Mapped[str] = mapped_column(String(100), nullable=False)  # 'transcript', 'manual', 'screenshot'
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)

    session: Mapped["Session"] = relationship("Session", back_populates="question_answers")


class Resume(Base):
    __tablename__ = "resumes"
    
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    parsed_content: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    uploaded_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)
    
    introduction: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    professional_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    career_journey: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    strengths: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    project_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    user: Mapped[Optional["User"]] = relationship("User", back_populates="resumes")


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"
    
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    document_name: Mapped[str] = mapped_column(String(255), nullable=False)
    document_type: Mapped[str] = mapped_column(String(100), default="text")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)

    user: Mapped[Optional["User"]] = relationship("User", back_populates="knowledge_documents")


class MockInterview(Base):
    __tablename__ = "mock_interviews"
    
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    company: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(255), nullable=False)
    interview_type: Mapped[str] = mapped_column(String(100), nullable=False)
    jd: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    duration: Mapped[str] = mapped_column(String(100), nullable=False)
    history_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)

    user: Mapped[Optional["User"]] = relationship("User", back_populates="mock_interviews")


class AdminEmail(Base):
    __tablename__ = "admin_emails"
    
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)


class AdminTwoStep(Base):
    """An admin's authenticator app (core/two_step.py). enabled_at is NULL until a first code proved it works;
    verified_* is the one sign-in that passed the step, and until when."""
    __tablename__ = "admin_two_step"

    user_id: Mapped[uuid.UUID] = mapped_column(GUID, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    enabled_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    last_step: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    recovery_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    locked_until: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    verified_credential: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    verified_until: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=datetime.utcnow)


class IntelligenceConsent(Base):
    """Opt-in to shared Interview Intelligence (LLD #32). One row per user; the durable source of truth
    (the cache only mirrors it). Withdrawal is recorded, never silently reset by other writes."""
    __tablename__ = "intelligence_consents"

    user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="declined")  # consented | declined | withdrawn
    basis: Mapped[str] = mapped_column(String(50), nullable=False, default="explicit_opt_in")
    policy_version: Mapped[str] = mapped_column(String(20), nullable=False, default="2026-12")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    withdrawn_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)


class InterviewExperience(Base):
    """One contributed interview question (LLD #33). Private until processed under valid consent; the
    stored text is anonymized. user_id links it for withdrawal/deletion and is never exposed in patterns."""
    __tablename__ = "interview_experiences"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)  # NULL for curated public bank
    session_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_type: Mapped[str] = mapped_column(String(30), nullable=False)  # consented_session | user_contributed | curated_public_bank
    company: Mapped[Optional[str]] = mapped_column(String(120), index=True, nullable=True)
    role: Mapped[Optional[str]] = mapped_column(String(120), index=True, nullable=True)
    stage: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    question_text: Mapped[str] = mapped_column(Text, nullable=False)        # anonymized on write
    topic: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")  # pending | processed | skipped
    skip_reason: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)
    processed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)


class InterviewQuestionPattern(Base):
    """Aggregated, anonymized pattern (LLD #33): how often a topic was reported for a company/role/stage
    segment. Rebuilt from the current processed experiences, so a withdrawal or deletion removes its
    contribution. Labeled as a RoundMate dataset observation, not official company data."""
    __tablename__ = "interview_question_patterns"
    __table_args__ = (UniqueConstraint("segment_key", "topic", name="uq_interview_pattern_segment_topic"),)

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    segment_key: Mapped[str] = mapped_column(String(64), index=True, nullable=False)  # sha256(company|role|stage)[:64]
    company: Mapped[str] = mapped_column(String(120), nullable=False, default="all")
    role: Mapped[str] = mapped_column(String(120), nullable=False, default="all")
    stage: Mapped[str] = mapped_column(String(60), nullable=False, default="all")
    topic: Mapped[str] = mapped_column(String(120), nullable=False)
    source_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    example_question: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # anonymized, only shown when k-anonymous
    freshness_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)


class DeletionRequest(Base):
    """Durable record of a privacy deletion (LLD #49): what was asked, and when it finished.

    Holds no personal data: the subject is a SHA-256 of the user id (so the record survives an
    account deletion and the owner can still check it), and `stores` lists store names only.
    """
    __tablename__ = "deletion_requests"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    subject_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    scope: Mapped[str] = mapped_column(String(20), nullable=False)        # session | data | account
    status: Mapped[str] = mapped_column(String(20), default="scheduled", nullable=False)  # scheduled | completed | failed
    job_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    stores: Mapped[Optional[str]] = mapped_column(Text, nullable=True)    # JSON list of store names
    error: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, nullable=False)
    completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)


class TokenLedger(Base):
    """Append-only record of every token/subscription change (purchase, grant, adjust, charge).
    Unique (session_id, block_index) => a live half hour is charged once; unique external_ref =>
    a purchase is credited once."""
    __tablename__ = "token_ledger"
    __table_args__ = (
        UniqueConstraint("session_id", "block_index", name="uq_token_ledger_session_block"),
        UniqueConstraint("external_ref", name="uq_token_ledger_external_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # purchase|grant|adjust|charge
    amount: Mapped[float] = mapped_column(Float, default=0.0)      # tokens; negative for charges
    balance_after: Mapped[float] = mapped_column(Float, default=0.0)
    session_id: Mapped[Optional[str]] = mapped_column(UUIDStr, ForeignKey("sessions.id", ondelete="SET NULL"), index=True, nullable=True)
    block_index: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    external_ref: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    plan_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)


class PlanLimit(Base):
    """Per-plan usage limits (LLD #60). plan_name matches users.plan; "*" is the default row.
    NULL = no plan-specific limit (global settings apply / daily counter unlimited)."""
    __tablename__ = "plan_limits"

    plan_name: Mapped[str] = mapped_column(String(100), primary_key=True)
    daily_audio_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    daily_answers: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    max_concurrent_sockets: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    max_session_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_id: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)
    user_email: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)
    type: Mapped[str] = mapped_column(String(50), default="info")
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    duration: Mapped[int] = mapped_column(Integer, default=4500)
    target_screen: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    target_tab: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)


class SupportTicket(Base):
    __tablename__ = "support_tickets"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_email: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    user_name: Mapped[str] = mapped_column(String(255), default="Anonymous")
    user_photo: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(100), default="General")
    status: Mapped[str] = mapped_column(String(50), default="Open")
    priority: Mapped[str] = mapped_column(String(50), default="Medium")
    created_time: Mapped[str] = mapped_column(String(100), default="Recently")
    messages_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AITokenUsage(Base):
    __tablename__ = "ai_token_usage"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[str]] = mapped_column(UUIDStr, ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True)
    session_id: Mapped[Optional[str]] = mapped_column(UUIDStr, ForeignKey("sessions.id", ondelete="SET NULL"), index=True, nullable=True)
    endpoint: Mapped[str] = mapped_column(String(100), default="/api/answer/stream")
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    provider: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    trace_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    generation_id: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)


class PlatformHealthCheck(Base):
    """Latest recorded check for one supported interview platform (one row per platform).

    Written by admins or by the stealth-verify automation (updated_by "automation:..."),
    see app/api/platform_health.py. A platform with no row is
    "not reported"; nothing here is inferred or defaulted.
    """
    __tablename__ = "platform_health_checks"

    platform_id: Mapped[str] = mapped_column(String(50), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    checked_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    result: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    troubleshooting: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PlatformTestReport(Base):
    """Full report of the LATEST automated test run for one platform (one row per platform).

    A new run replaces the previous report and its screenshots, so admins always see the most
    recent run, whether it passed, failed or aborted. See app/api/platform_reports.py.
    """
    __tablename__ = "platform_test_reports"

    platform_id: Mapped[str] = mapped_column(String(50), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # operational | warning | failed
    started_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    finished_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    steps_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    passed_count: Mapped[int] = mapped_column(Integer, default=0)
    total_count: Mapped[int] = mapped_column(Integer, default=0)
    host: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PlatformTestScreenshot(Base):
    """A screenshot attached to a platform's latest test report. Deleted when the report is replaced."""
    __tablename__ = "platform_test_screenshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    platform_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("platform_test_reports.platform_id", ondelete="CASCADE"), index=True, nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    caption: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    content_type: Mapped[str] = mapped_column(String(50), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)


class SemanticEmbedding(Base):
    """
    High-dimensional vector embedding record supporting pgvector semantic retrieval
    for candidate resumes, technical knowledge documents, and interview question banks.
    """
    __tablename__ = "semantic_embeddings"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[str]] = mapped_column(UUIDStr, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=True)
    source_type: Mapped[str] = mapped_column(String(100), index=True, nullable=False)  # 'resume', 'knowledge_document', 'interview_bank', 'session_qa'
    source_id: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)
    chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    chunk_text: Mapped[str] = mapped_column(Text, nullable=False)
    tsv_content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # legacy pre-computed tokens; Postgres searches `tsv` (0016)
    embedding_json: Mapped[str] = mapped_column(Text, nullable=False)  # JSON-encoded float array (768-dim)
    # Which model produced the vector (e.g. "openai:text-embedding-3-small@768"). Only same-model rows are
    # compared. NULL = legacy row from before 0006 (mixed spaces): excluded from vector search, FTS only.
    # On Postgres the same vector is also stored in `embedding_vec vector(768)` (raw SQL, migration 0006).
    embedding_model: Mapped[Optional[str]] = mapped_column(String(100), index=True, nullable=True)
    metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # R3 structured chunking (migration 0017). NULL on rows indexed before it (treated as searchable chunks).
    # "child" rows are searched; "parent" rows hold a whole section for context and are never searched.
    chunk_level: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    parent_id: Mapped[Optional[uuid.UUID]] = mapped_column(GUID, nullable=True, index=True)
    section_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)  # sha256 of normalised body
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)

    __table_args__ = (
        Index("ix_semantic_embeddings_owner_source_model", "user_id", "source_type", "embedding_model"),
        Index("ix_semantic_embeddings_owner_hash", "user_id", "content_hash"),
    )


# =====================================================================
# LLD v1.3 Core Lifecycle, Evidence & Provenance Entities
# =====================================================================

class TranscriptSegment(Base):
    """Immutable raw ASR transcript segment paired with derived normalized/corrected text."""
    __tablename__ = "transcript_segments"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(UUIDStr, ForeignKey("sessions.id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id: Mapped[Optional[str]] = mapped_column(UUIDStr, index=True, nullable=True)
    sequence: Mapped[int] = mapped_column(Integer, default=0)
    speaker: Mapped[str] = mapped_column(String(100), default="interviewer")
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    corrected_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    is_final: Mapped[bool] = mapped_column(Boolean, default=False)
    speech_final: Mapped[bool] = mapped_column(Boolean, default=False)
    processor_version: Mapped[str] = mapped_column(String(50), default="v1.3")
    request_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    start_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # ASR discontinuity record (LLD #20): no words are invented for the gap; raw_text stays "".
    is_gap: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=sa_false())
    gap_reason: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    # Correction provenance (LLD #22): why the corrected text differs (or why correction abstained),
    # and JSON {"replacements": [...], "asr_alternatives": [...]}. raw_text is never modified.
    correction_reason: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    correction_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)


class ConversationTurn(Base):
    """Durable dialogue turn linking question interpretation, answer generation, and timings."""
    __tablename__ = "conversation_turns"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(UUIDStr, ForeignKey("sessions.id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id: Mapped[Optional[str]] = mapped_column(UUIDStr, index=True, nullable=True)
    turn_index: Mapped[int] = mapped_column(Integer, default=0)
    question_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    final_question: Mapped[str] = mapped_column(Text, nullable=False)
    final_answer: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    generation_id: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)
    topic: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    intent: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    # Follow-up/pronoun resolution (LLD #29): JSON {resolved, bound_entity, confidence, evidence}.
    resolution_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)


class QuestionEvent(Base):
    """Tracks question interpretation lifecycle and monotonic version transitions."""
    __tablename__ = "question_events"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(UUIDStr, ForeignKey("sessions.id", ondelete="CASCADE"), index=True, nullable=False)
    question_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    question_version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(50), default="predicted")  # predicted, revised, finalized, superseded
    question_text: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)


class QuestionPrediction(Base):
    """Stores interim speculative question predictions and promotion fingerprint metadata."""
    __tablename__ = "question_predictions"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    prediction_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    session_id: Mapped[str] = mapped_column(UUIDStr, ForeignKey("sessions.id", ondelete="CASCADE"), index=True, nullable=False)
    question_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    predicted_question: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    fingerprint: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    was_promoted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)


class AnswerGeneration(Base):
    """Tracks provisional and final LLM answer generations, supersession, and context fingerprints."""
    __tablename__ = "answer_generations"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    generation_id: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    session_id: Mapped[str] = mapped_column(UUIDStr, ForeignKey("sessions.id", ondelete="CASCADE"), index=True, nullable=False)
    question_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    question_version: Mapped[int] = mapped_column(Integer, default=1)
    generation_version: Mapped[int] = mapped_column(Integer, default=1)
    is_provisional: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(50), default="started")  # started, completed, cancelled, failed; provisional outcome: promoted, superseded, discarded
    provider: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    model_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    context_fingerprint: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    # The generation that replaced this one (answer_generations.generation_id); NULL if it is deleted.
    superseded_by_id: Mapped[Optional[str]] = mapped_column(
        String(255),
        ForeignKey("answer_generations.generation_id", ondelete="SET NULL", name="fk_answer_generations_superseded_by"),
        nullable=True,
    )
    answer_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Deterministic post-generation checks (LLD #15): "passed" | "flagged" | NULL (not run).
    validation_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # R5: JSON list of the retrieved sources that went into the prompt (ids, types, headings, scores; no text).
    source_manifest: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)


class CandidateProfile(Base):
    """Structured verified candidate profile separate from raw uploaded resume text."""
    __tablename__ = "candidate_profiles"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(UUIDStr, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id: Mapped[Optional[str]] = mapped_column(UUIDStr, index=True, nullable=True)
    profile_version: Mapped[int] = mapped_column(Integer, default=1)
    skills_json: Mapped[str] = mapped_column(Text, default="[]")
    verified_facts_json: Mapped[str] = mapped_column(Text, default="[]")
    verification_status: Mapped[str] = mapped_column(String(50), default="imported")  # imported, user_confirmed
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class CandidateProject(Base):
    """Verified candidate project ownership and technical evidence for truthfulness guard."""
    __tablename__ = "candidate_projects"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    profile_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("candidate_profiles.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[str] = mapped_column(UUIDStr, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    project_name: Mapped[str] = mapped_column(String(255), nullable=False)
    ownership_role: Mapped[str] = mapped_column(String(255), nullable=False)
    evidence_source: Mapped[str] = mapped_column(String(100), default="resume")  # resume, user_confirmed, session_statement
    tech_stack_json: Mapped[str] = mapped_column(Text, default="[]")
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)


class SourceProvenance(Base):
    """Tracks evidence source origin, tenant/ACL scope, and permissions for RAG chunks."""
    __tablename__ = "source_provenance"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(UUIDStr, index=True, nullable=False)
    user_id: Mapped[Optional[str]] = mapped_column(UUIDStr, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=True)
    document_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    access_scope: Mapped[str] = mapped_column(String(50), default="private")  # private, tenant, shared_opt_in
    document_version: Mapped[int] = mapped_column(Integer, default=1)
    checksum: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    storage_key: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)  # S3/R2 object key
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)


class LLMModelRegistryRecord(Base):
    """Persisted LLM model capabilities, pricing, and availability configuration."""
    __tablename__ = "llm_model_registry"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    model_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    supports_streaming: Mapped[bool] = mapped_column(Boolean, default=True)
    context_window: Mapped[int] = mapped_column(Integer, default=128000)
    input_cost_per_1m: Mapped[float] = mapped_column(Float, default=0.0)
    output_cost_per_1m: Mapped[float] = mapped_column(Float, default=0.0)
    avg_ttft_ms: Mapped[int] = mapped_column(Integer, default=500)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # B.11: which models Auto may use for live answers, and their cold-start quality tier. live_eligible NULL on
    # every row = the in-code candidate list; tier_prior NULL = the in-code QUALITY_PRIOR.
    live_eligible: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    tier_prior: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)



class ModelCatalogEntry(Base):
    """One model the apps can offer (admin-managed): the name the apps send, the provider and the provider's own
    model id it maps to, and the text the picker shows. in_auto lets Auto route to it; is_active hides it."""
    __tablename__ = "model_catalog"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    alias: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    real_model_id: Mapped[str] = mapped_column(String(100), nullable=False)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    caption: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    in_auto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class RouteDecision(Base):
    """One row per streamed LLM generation: which models the router planned, which answered, and how fast.
    IDs, model ids, timings and reason codes only; never prompts, answers or transcripts (LLD #9)."""
    __tablename__ = "route_decisions"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)
    trace_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    task: Mapped[str] = mapped_column(String(30), nullable=False)
    routing_mode: Mapped[str] = mapped_column(String(10), nullable=False)        # smart | legacy
    policy_version: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    requested_model: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    chain: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)     # planned order, comma-separated
    reasons: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)   # reason codes, comma-separated
    model_used: Mapped[Optional[str]] = mapped_column(String(120), nullable=True, index=True)
    provider: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    failovers: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_token_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)              # ok | error | cancelled
    question_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)   # routing.profile type (B.4)
    hedged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)     # a backup raced the primary


class ModelQuality(Base):
    """R7 phase 4: offline eval score per (task, model), written by scripts/eval_model_quality.py and read by the
    router. Numbers and model ids only."""
    __tablename__ = "model_quality"
    __table_args__ = (UniqueConstraint("task", "question_type", "model_id", name="uq_model_quality_task_type_model"),)

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    task: Mapped[str] = mapped_column(String(30), nullable=False)
    question_type: Mapped[str] = mapped_column(String(20), nullable=False, default="any")  # routing.profile type
    model_id: Mapped[str] = mapped_column(String(120), nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False)             # 0..1, rule pass rate
    samples: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ttft_p50_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    eval_set: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)


class MockInterviewState(Base):
    """R7 phase 2: server-side state of one mock interview (PLANNING -> ASKING -> WAITING -> EVALUATING -> ADAPT
    -> ... -> SUMMARY). Every transition bumps `version`; writes are compare-and-set on it, so a duplicate request
    or a restart can't corrupt an interview."""
    __tablename__ = "mock_interview_state"

    interview_id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    company: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    interview_type: Mapped[str] = mapped_column(String(100), nullable=False, default="Mixed")
    jd: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    plan_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")      # topics, in order
    round: Mapped[int] = mapped_column(Integer, nullable=False, default=0)          # index into the plan
    probes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)         # follow-ups on this topic
    current_question: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    history_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")   # capped Q/A/score list
    summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, index=True)


class Company(Base):
    """One company the apps suggest when a user types a target company (our own directory, loaded by
    scripts/import_companies.py). popularity ranks suggestions (higher = better known); logo_url is the
    source's logo when it has one (the apps fall back to a favicon from the domain)."""
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    source_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    domain: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    logo_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    popularity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (UniqueConstraint("source", "source_id", name="uq_companies_source_id"),)


class CompanySearchKey(Base):
    """Normalized prefixes a company can be found by: its full name, the name with spaces removed, each later
    word onward ("consultancy services" for Tata Consultancy Services), aliases and the domain's first label.
    kind: name | alias | word."""
    __tablename__ = "company_search_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="CASCADE"),
                                            nullable=False, index=True)
    key: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)

    __table_args__ = (
        Index("ix_company_search_keys_key", "key", postgresql_ops={"key": "varchar_pattern_ops"}),
    )



@event.listens_for(AITokenUsage, "after_insert")
def _count_ai_cost(_mapper, _connection, row: AITokenUsage) -> None:
    """Every usage row, whichever endpoint wrote it, counts toward the hourly AI-spend alert."""
    from app.core.alerts import record_ai_cost
    try:
        record_ai_cost(float(row.estimated_cost_usd or 0))
    except Exception:
        pass   # an alert must never fail a write
