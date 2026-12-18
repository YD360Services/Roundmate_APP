"""End-of-session summary generation. Moved out of app/api/sessions.py so the job queue no longer
imports the HTTP layer (LLD #3 dependency direction: api -> services -> platform)."""
from app.core.untrusted import DATA_REMINDER, DATA_RULE, defuse, fence
from app.services.speaker_roles import display_label
import uuid
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories import SessionRepository


async def generate_session_summary_if_needed(session_id: uuid.UUID, db: AsyncSession, repo: SessionRepository) -> Optional[str]:
    import logging
    logger = logging.getLogger("roundmate.sessions")
    try:
        from app.cache.redis import redis_cache
        from app.db.repositories import TranscriptRepository, QARepository
        from app.routing.features import SUMMARY
        from app.services.ai_service import call_llm, failover_model_chain, record_model_outcome

        db_session = await repo.get_by_id(session_id)
        if not db_session:
            return None

        company = db_session.company_name or "Target Company"
        role = db_session.role_name or "Software Engineer"

        # 1. Retrieve Redis transcript if available
        transcript_text = ""
        try:
            redis_transcript = await redis_cache.get_transcript(str(session_id))
            if redis_transcript and redis_transcript.strip():
                transcript_text = redis_transcript.strip()
        except Exception:
            pass

        # 2. Retrieve PostgreSQL database transcripts
        t_repo = TranscriptRepository(db)
        qa_repo = QARepository(db)

        db_transcripts = await t_repo.list_by_session(session_id)
        db_qas = await qa_repo.list_by_session(session_id)

        combined_log_parts = []
        if transcript_text:
            combined_log_parts.append(f"Full Audio Stream Transcript:\n{transcript_text}")
        elif db_transcripts:
            for t in db_transcripts:
                speaker_label = ("Candidate" if t.speaker == "you" else ("Session Audio" if t.speaker == "full_session" else (display_label(t.speaker) if (t.speaker or "").startswith("interviewer") else t.speaker)))
                combined_log_parts.append(f"[{speaker_label}]: {t.content}")

        if db_qas:
            combined_log_parts.append("\nQuestions & Answers Exchanged:")
            for qa in db_qas:
                combined_log_parts.append(f"Question: {qa.question}\nAnswer Given: {qa.answer}")

        full_session_log = "\n\n".join(combined_log_parts).strip()

        if not full_session_log:
            logger.info(f"No transcript or QA logs available to generate summary for session {session_id}")
            return None

        summary_prompt = f"""
Analyze the following interview preparation session for a {defuse(role)} position at {defuse(company)}.
Create a high-impact, professional summary and performance breakdown of the session.

Session Transcript & Questions Log:
{fence("session_log", full_session_log)}

{DATA_REMINDER}

Please format the summary with the following clear markdown structure:
### 1. Executive Summary
- Brief 2-sentence overview of the session scope and performance.

### 2. Key Questions & Topics Covered
- Bulleted list of primary technical and behavioral interview questions asked.

### 3. Key Strengths Demonstrated
- Highlights of strong responses, algorithmic concepts, and system architecture depth.

### 4. Actionable Improvements & Next Steps
- Constructive feedback on edge cases to cover, clearer explanations, and areas for improvement in future rounds.
"""
        system_prompt = "You are a Principal Software Engineer and hiring manager. Generate an actionable, structured, professional markdown summary of this interview session. " + DATA_RULE
        # Routed like live answers: scored chain (speed, errors, eval quality, price), circuit breakers, and each
        # outcome feeds the router's stats. Nothing canned: if every model fails, there is no summary.
        summary_text = ""
        for model in failover_model_chain(None, system_prompt, task=SUMMARY):
            try:
                summary_text = await call_llm(prompt=summary_prompt, system_prompt=system_prompt, model=model,
                                              throw_on_error=True, temperature=0.3)
            except Exception as exc:
                record_model_outcome(model, ok=False, exc=exc)
                logger.warning(f"[Summary] model={model} failed ({type(exc).__name__}); trying next model")
                continue
            record_model_outcome(model, ok=True)
            break
        if not summary_text:
            logger.error(f"No model produced a summary for session {session_id}")
        if summary_text and summary_text.strip():
            await repo.update(session_id, summary=summary_text.strip())
            await db.commit()
            return summary_text.strip()
    except Exception as err:
        logger.error(f"Error generating session summary: {err}", exc_info=True)
    return None
