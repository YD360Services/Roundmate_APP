"""
LLD v1.3 Items 44 & 45: Streaming Answer Validation & Provenance Persistence.
- Per-chunk validation against session, question_version, and generation_version.
- Deterministic check for unsupported first-person claims when candidate lacks verified evidence.
- Idempotent persistence of AnswerGeneration records.
"""
import re
from datetime import datetime
from typing import Any, Dict, List, Optional
from app.cache.redis import ValkeySessionCoordinator


_WORD_RE = re.compile(r"[a-z][a-z0-9+#.]{2,}")
_STOPWORDS = frozenset("""
the and for are but not you your yours with this that these those what which who whom whose when where why how
can could would should will shall may might must have has had having was were been being does did doing about
into from over under than then them they their there here also just very more most some any all each every
other such only own same too out off again further once tell explain describe give example walk through talk
know think mean like please would okay right well really using used use way ways thing things
""".split())


def _stem(word: str) -> str:
    for suffix in ("ations", "ation", "ings", "ing", "ies", "ed", "es", "s"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def _content_terms(text: str) -> set:
    return {_stem(w.strip(".")) for w in _WORD_RE.findall((text or "").lower()) if w.strip(".") not in _STOPWORDS}


_FIRST_PERSON_CLAIM_RE = re.compile(
    r"\b(i built|i implemented|i designed|i deployed|i led|i migrated|i shipped|i owned"
    r"|i['’]ve (?:built|deployed|managed|led|shipped)"
    r"|in my (?:last|previous|current) (?:role|job|company|team|project)"
    r"|at my (?:last|previous|current) (?:company|job|role|team)"
    r"|when i was at|my team and i)\b",
    re.IGNORECASE,
)


class ResponseValidator:
    @staticmethod
    async def validate_chunk_currency(
        session_id: str,
        question_id: str,
        expected_q_ver: int,
        expected_gen_ver: int,
    ) -> bool:
        """Rejects late/stale chunks even when upstream provider cancellation is best-effort."""
        curr_q_v, curr_g_v = await ValkeySessionCoordinator.get_state(session_id, question_id=question_id)
        return curr_q_v == expected_q_ver and curr_g_v == expected_gen_ver

    @staticmethod
    def check_unsupported_first_person_claims(
        answer_text: str,
        allow_first_person_claims: bool,
    ) -> Dict[str, Any]:
        """Deterministic guard against fabricated personal experience claims."""
        if allow_first_person_claims or not answer_text:
            return {"valid": True, "flagged_phrases": []}
        matches = _FIRST_PERSON_CLAIM_RE.findall(answer_text)
        return {
            "valid": len(matches) == 0,
            "flagged_phrases": matches,
        }

    # A question needs this many content words before relevance is judged ("Tell me about
    # yourself" has too few to say anything), and the answer must share this share of them.
    MIN_QUESTION_TERMS = 3
    MIN_OVERLAP = 0.15

    @staticmethod
    def check_relevance(question: str, answer_text: str) -> Dict[str, Any]:
        """Deterministic relevance guard (LLD #44): does the answer talk about what was asked?
        Word overlap on content terms, no second LLM call. Returns judged=False when the question is
        too short to judge, so it never flags open questions."""
        q_terms = _content_terms(question)
        if len(q_terms) < ResponseValidator.MIN_QUESTION_TERMS or not answer_text:
            return {"relevant": True, "judged": False, "overlap": None}
        a_terms = _content_terms(answer_text)
        overlap = len(q_terms & a_terms) / len(q_terms)
        return {"relevant": overlap >= ResponseValidator.MIN_OVERLAP, "judged": True, "overlap": round(overlap, 3)}

    @staticmethod
    def validate_completed_answer(question: str, answer_text: str, allow_first_person_claims: bool) -> Dict[str, Any]:
        """Every completed-answer check in one place; status is "passed" or "flagged"."""
        claim = ResponseValidator.check_unsupported_first_person_claims(answer_text, allow_first_person_claims)
        relevance = ResponseValidator.check_relevance(question, answer_text)
        ok = bool(claim["valid"]) and bool(relevance["relevant"])
        return {"valid": ok, "status": "passed" if ok else "flagged", "claim": claim, "relevance": relevance,
                "flagged_phrases": claim["flagged_phrases"]}


class AnswerProvenanceService:
    @staticmethod
    async def persist_generation(
        db,
        generation_id: str,
        session_id: str,
        question_id: str,
        question_version: int,
        generation_version: int,
        is_provisional: bool,
        status: str,
        provider: Optional[str] = None,
        model_id: Optional[str] = None,
        context_fingerprint: Optional[str] = None,
        answer_text: Optional[str] = None,
        superseded_by_id: Optional[str] = None,
        validation_status: Optional[str] = None,
        source_manifest: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Idempotent write to answer_generations table. `source_manifest` (R5) holds ids only, never text."""
        import json as _json
        manifest_json = _json.dumps(source_manifest, separators=(",", ":"), default=str) if source_manifest else None
        from sqlalchemy import select
        from app.db.models import AnswerGeneration

        res = await db.execute(select(AnswerGeneration).where(AnswerGeneration.generation_id == generation_id))
        existing = res.scalar_one_or_none()
        if existing:
            # A provisional answer's outcome (promoted / superseded / discarded) is final: a late
            # "completed" or "cancelled" write from its own stream must not overwrite it (LLD #45).
            if not (existing.status in ("promoted", "superseded", "discarded")
                    and status in ("started", "completed", "cancelled")):
                existing.status = status
            if answer_text is not None:
                existing.answer_text = answer_text
            if superseded_by_id is not None:
                existing.superseded_by_id = superseded_by_id
            if validation_status is not None:
                existing.validation_status = validation_status
            if manifest_json is not None:
                existing.source_manifest = manifest_json
            if status == "completed":
                existing.completed_at = datetime.utcnow()
        else:
            db.add(
                AnswerGeneration(
                    generation_id=generation_id,
                    session_id=session_id,
                    question_id=question_id,
                    question_version=question_version,
                    generation_version=generation_version,
                    is_provisional=is_provisional,
                    status=status,
                    provider=provider,
                    model_id=model_id,
                    context_fingerprint=context_fingerprint,
                    superseded_by_id=superseded_by_id,
                    answer_text=answer_text,
                    validation_status=validation_status,
                    source_manifest=manifest_json,
                    completed_at=datetime.utcnow() if status == "completed" else None,
                )
            )
        await db.commit()
