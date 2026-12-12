"""Typed ingestion contracts (R6): background-job payloads and the per-document profile stored with chunks.

Job payloads carry ids and checksums only, never private document text (LLD #34). The one exception is the public
seed path (`interview_bank`), which has no database row to read from.
"""
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

PRIVATE_SOURCE_TYPES = ("resume", "knowledge")
PUBLIC_SOURCE_TYPES = ("interview_bank", "public_web")

DocType = Literal["resume", "job_description", "question_bank", "interview_experience", "technical_doc", "notes"]


class DocumentIngestionJob(BaseModel):
    """Payload of the `document_ingestion` job."""
    model_config = ConfigDict(extra="ignore")

    user_id: Optional[str] = None
    source_type: str = "knowledge"
    source_id: Optional[str] = None
    checksum: Optional[str] = Field(default=None, max_length=128)
    content: Optional[str] = Field(default=None, max_length=2_000_000)   # public seed text only

    @field_validator("source_type")
    @classmethod
    def _known_type(cls, v: str) -> str:
        if v not in PRIVATE_SOURCE_TYPES + PUBLIC_SOURCE_TYPES:
            raise ValueError(f"unknown source_type {v!r}")
        return v

    def owner_problem(self) -> Optional[str]:
        """A private document without an owner would become a shared chunk every user can see (LLD #36)."""
        if self.source_type in PRIVATE_SOURCE_TYPES and not self.user_id:
            return "owner_required"
        if self.source_type in PRIVATE_SOURCE_TYPES and self.content:
            return "private_text_in_payload"
        return None


class PublicSourceFetchJob(BaseModel):
    """Payload of the `public_source_fetch` job. An admin enqueues it; the URL must be on the allowlist."""
    model_config = ConfigDict(extra="ignore")

    url: str = Field(max_length=2048)
    requested_by: Optional[str] = None      # admin user id, for the audit trail
    label: Optional[str] = Field(default=None, max_length=200)

    @field_validator("url")
    @classmethod
    def _https(cls, v: str) -> str:
        if not v.lower().startswith("https://"):
            raise ValueError("only https URLs are fetched")
        return v


class DocumentProfile(BaseModel):
    """What a document is and what it is about. Filled by rules (no LLM call), stored in every chunk's metadata."""
    doc_type: DocType = "notes"
    doc_type_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    language: str = "und"                   # ISO 639-1, or "und" when undetermined
    language_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    companies: List[str] = Field(default_factory=list, max_length=10)
    roles: List[str] = Field(default_factory=list, max_length=10)
    skills: List[str] = Field(default_factory=list, max_length=40)
    years: List[int] = Field(default_factory=list, max_length=20)
    pii_redacted: dict = Field(default_factory=dict)   # kind -> count, for public sources only
    profiler: str = "rules-v1"

    def as_metadata(self) -> dict:
        return self.model_dump(exclude_defaults=False)


class PublicPage(BaseModel):
    """A fetched and cleaned public page, before indexing."""
    url: str
    final_url: str
    title: str = ""
    text: str
    fetched_at: datetime
    content_type: str = ""
    bytes: int = 0
