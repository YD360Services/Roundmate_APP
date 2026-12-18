"""Everything we hold about one user, as one JSON file (the privacy policy's "data portability" right).

The stores mirror execute_privacy_deletion in core/job_queue.py: what account deletion removes or de-identifies is
what an export contains. NOT_EXPORTED lists the user-linked tables left out, with the reason, and a test fails when a
new table with user data is in neither list.

The file is built completely before any of it is sent (in memory up to a few MB, then in a temporary file that has no
name on disk), so a database error is a clean error instead of a half file, and a slow download never holds a
database connection.
"""
import asyncio
import json
import tempfile
import uuid
from datetime import date, datetime
from typing import IO, Any, AsyncIterator, List, Sequence

from sqlalchemy import Uuid, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    GUID,
    AITokenUsage, AnswerGeneration, CandidateProfile, CandidateProject, ConversationTurn, IntelligenceConsent,
    InterviewExperience, JobDescription, KnowledgeDocument, MockInterview, MockInterviewState, Notification,
    QuestionAnswer, QuestionEvent, QuestionPrediction, Resume, Session, SupportTicket, TokenLedger, TranscriptBlock,
    TranscriptSegment, User,
)

FORMAT_VERSION = 1
MAX_MEMORY_BYTES = 4 * 1024 * 1024
CHUNK = 64 * 1024
_ID_BATCH = 200

# An allow-list: credentials and session state on the users row must never be added by accident.
USER_FIELDS = ("id", "email", "name", "plan", "subscription_plan", "subscription_expires_at", "tokens_balance",
               "tokens_used", "default_model", "active_device_type", "last_active_at", "created_at", "updated_at")
# Internal bookkeeping, and the id of the staff member who made an adjustment.
HIDDEN_FIELDS = {"tenant_id", "trace_id", "created_by", "context_fingerprint", "fingerprint"}

BY_USER: Sequence[Any] = (Resume, KnowledgeDocument, JobDescription, MockInterview, MockInterviewState,
                          CandidateProfile, CandidateProject, InterviewExperience, IntelligenceConsent, TokenLedger,
                          AITokenUsage)
BY_SESSION: Sequence[Any] = (TranscriptBlock, TranscriptSegment, QuestionAnswer, ConversationTurn, AnswerGeneration,
                             QuestionEvent, QuestionPrediction)
BY_EMAIL: Sequence[Any] = (Notification, SupportTicket)
NOT_EXPORTED = {
    "semantic_embeddings": "search index computed from the resumes and documents in this file",
    "admin_two_step": "sign-in security data of staff accounts",
    "source_provenance": "storage bookkeeping for the same documents",
}

# At most two exports are built at a time, so exports can't take the database from live interviews.
_slots = asyncio.Semaphore(2)


def _value(name: str, value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if name.endswith("_json") or name == "source_manifest":
        try:
            return json.loads(value) if value else value
        except (TypeError, ValueError):
            return value
    return value


def ids_for(column: Any, ids: Sequence[uuid.UUID]) -> List[Any]:
    """The ids in the form this column takes. Postgres uuid columns refuse text, and the text columns refuse uuids."""
    return list(ids) if isinstance(column.type, (GUID, Uuid)) else [str(i) for i in ids]


async def _write_rows(out: IO[bytes], db: AsyncSession, model: Any, wheres: List[Any]) -> None:
    """One JSON array holding every matching row. Rows are read in batches, never all at once."""
    names = [c.key for c in model.__mapper__.column_attrs if c.key not in HIDDEN_FIELDS]
    out.write(json.dumps(model.__tablename__).encode() + b": [")
    first = True
    for where in wheres:
        stmt = select(*(getattr(model, n) for n in names)).where(where)
        rows = await db.stream(stmt.execution_options(yield_per=200))
        async for row in rows:
            out.write(b"\n" if first else b",\n")
            first = False
            out.write(json.dumps({n: _value(n, v) for n, v in zip(names, row)}, ensure_ascii=False).encode("utf-8"))
    out.write(b"],\n")


async def build_export(db: AsyncSession, user_id: uuid.UUID) -> IO[bytes]:
    """The finished export, positioned at its start. The caller closes it."""
    async with _slots:
        out: IO[bytes] = tempfile.SpooledTemporaryFile(max_size=MAX_MEMORY_BYTES)  # type: ignore[assignment]
        try:
            user = await db.get(User, user_id)
            if user is None:
                raise LookupError("no such user")
            uid = str(user_id)
            out.write(b"{\n")
            for key, val in (("format_version", FORMAT_VERSION),
                             ("exported_at", datetime.utcnow().isoformat() + "Z"),
                             ("not_included", NOT_EXPORTED),
                             ("account", {f: _value(f, getattr(user, f)) for f in USER_FIELDS})):
                out.write(f"{json.dumps(key)}: {json.dumps(val, ensure_ascii=False)},\n".encode("utf-8"))
            for model in BY_USER:
                column = model.user_id
                await _write_rows(out, db, model, [column == ids_for(column, [user_id])[0]])
            email = (user.email or "").strip().lower()
            for model in BY_EMAIL:
                owned = func.lower(model.user_email) == email
                await _write_rows(out, db, model,
                                  [or_(model.user_id == uid, owned) if hasattr(model, "user_id") else owned])
            await _write_rows(out, db, Session, [Session.user_id == user_id])
            ids = list((await db.execute(select(Session.id).where(Session.user_id == user_id))).scalars())
            for model in BY_SESSION:
                column = model.session_id
                wanted = ids_for(column, ids)
                await _write_rows(out, db, model,
                                  [column.in_(wanted[i:i + _ID_BATCH]) for i in range(0, len(wanted), _ID_BATCH)])
            out.write(b'"complete": true\n}\n')
            out.seek(0)
            return out
        except BaseException:
            out.close()
            raise


async def stream_file(file: IO[bytes]) -> AsyncIterator[bytes]:
    try:
        while chunk := file.read(CHUNK):
            yield chunk
    finally:
        file.close()
