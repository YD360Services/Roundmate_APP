"""Dual-Loop, server side: the candidate's own mock-interview answers become context for live answers.

Loop 1 (mock interview) already stores every question, the candidate's answer and its score in
`mock_interview_state.history_json`, per user. Loop 2 reads them here for the authenticated user only, so the same
practice answers reach the web app, the desktop app and the pre-warmed context alike. Nothing comes from the client.

Only the candidate's own words are used (never the AI's `suggested_answer`), only answers that scored at least
PRACTICE_MIN_SCORE, and only the few most relevant to the live question. They are context, never the answer itself.
"""
import json
import logging
import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cache.redis import redis_cache
from app.services.candidate_memory import CandidateMemoryStore, CandidateMemoryItem

logger = logging.getLogger("roundmate.practice_memory")

PRACTICE_MIN_SCORE = 60      # same bar the mock interviewer uses before it moves on from a topic
RECENT_INTERVIEWS = 10       # most recent mock interviews read per user
MAX_PRACTICE_ANSWERS = 50    # cap on answers kept per user
MAX_IN_PROMPT = 3            # practice answers added to one live prompt
CACHE_TTL_S = 600

PRACTICE_HEADER = "[Candidate's own mock-practice answers: their words and experience, use as context only]"


def practice_cache_key(user_id: Any) -> str:
    return f"ctx:practice:{user_id}"


async def invalidate_practice_answers(user_id: Any) -> None:
    """Forget the cached practice answers (a mock answer was just recorded). Never raises."""
    try:
        await redis_cache.delete_cached_item(practice_cache_key(user_id))
    except Exception as exc:
        logger.debug(f"[practice] cache invalidation skipped ({type(exc).__name__})")


def _answers_from_rows(rows: List[Any]) -> List[Dict[str, Any]]:
    """Rows newest first -> good answers, one per question (newest wins), capped."""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for row in rows:
        try:
            history = json.loads(row.history_json or "[]")
        except (TypeError, ValueError):
            continue
        if not isinstance(history, list):
            continue
        for item in reversed(history):  # newest answer first within an interview too
            if not isinstance(item, dict):
                continue
            question = str(item.get("question") or "").strip()
            answer = str(item.get("answer") or "").strip()
            score = item.get("score")
            if not question or not answer or not isinstance(score, (int, float)) or score < PRACTICE_MIN_SCORE:
                continue
            key = " ".join(question.lower().split())
            if key in seen:
                continue
            seen.add(key)
            out.append({"question": question, "answer": answer, "score": int(score),
                        "company": row.company or "", "role": row.role or ""})
            if len(out) >= MAX_PRACTICE_ANSWERS:
                return out
    return out


async def load_practice_answers(db: AsyncSession, user_id: Optional[uuid.UUID]) -> List[Dict[str, Any]]:
    """The user's good practice answers (cached briefly). Empty for anonymous callers or on any error."""
    if user_id is None:
        return []
    key = practice_cache_key(user_id)
    try:
        cached = await redis_cache.get_cached_item(key)
        if cached:
            data = json.loads(cached)
            if isinstance(data, list):
                return data
    except Exception:
        pass
    try:
        from app.db.models import MockInterviewState
        res = await db.execute(
            select(MockInterviewState)
            .where(MockInterviewState.user_id == user_id)
            .order_by(MockInterviewState.updated_at.desc())
            .limit(RECENT_INTERVIEWS)
        )
        answers = _answers_from_rows(list(res.scalars().all()))
    except Exception as exc:
        logger.warning(f"[practice] could not load practice answers ({type(exc).__name__})")
        return []
    try:
        await redis_cache.set_cached_item(key, json.dumps(answers), expire_seconds=CACHE_TTL_S)
    except Exception:
        pass
    return answers


def practice_context(answers: List[Dict[str, Any]], query: str, search_terms: List[str]) -> str:
    """The few practice answers most relevant to this question, formatted for the prompt; "" when none match."""
    if not answers:
        return ""
    items: List[CandidateMemoryItem] = []
    for a in answers:
        items.extend(CandidateMemoryStore.normalize_mock_qas([a], role=a.get("role", ""), company=a.get("company", "")))
    store = CandidateMemoryStore()
    store.add_memories(items)
    top = store.retrieve_top_memories(query=query, search_terms=search_terms, max_items=MAX_IN_PROMPT)
    if not top:
        return ""
    return PRACTICE_HEADER + "\n" + store.format_compact_context(top)
