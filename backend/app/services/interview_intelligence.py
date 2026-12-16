"""
Interview Intelligence (LLD #32/#33): governance, contributed experiences and anonymized patterns.

Rules this module enforces:
- Private sessions never become shared intelligence on their own. Only questions a user explicitly
  contributes, while their consent is "consented", are processed; consent is re-checked when the job
  runs, so a withdrawal in between wins.
- Consent lives in Postgres (`intelligence_consents`); the cache only mirrors it.
- Stored text is anonymized (emails, phone numbers, URLs, long digit runs removed) before it is saved.
- Patterns are rebuilt from the experiences that exist now, so a withdrawal or deletion removes its
  contribution. A pattern is only shown once at least `MIN_SOURCES` contributors reported it
  (k-anonymity), and it is labeled as a RoundMate dataset observation, not official company data.
"""
import hashlib
import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("roundmate.interview_intelligence")

MIN_SOURCES = 3
MAX_QUESTIONS_PER_SUBMISSION = 20
MAX_QUESTION_CHARS = 500
LABEL = "RoundMate dataset observation (not official company statistics)"


class InterviewIntelligenceGovernance:
    """Allowed-source rules, opt-in consent and withdrawal."""

    ALLOWED_SOURCE_TYPES = {"consented_session", "curated_public_bank", "user_contributed"}

    @classmethod
    def is_eligible_for_shared_intelligence(
        cls,
        source_type: str,
        opt_in_consent: bool,
        withdrawn: bool = False,
    ) -> Dict[str, Any]:
        if withdrawn:
            return {"allowed": False, "reason": "consent_withdrawn"}
        if source_type == "private_session" and not opt_in_consent:
            return {"allowed": False, "reason": "private_session_requires_explicit_opt_in"}
        if source_type not in cls.ALLOWED_SOURCE_TYPES and not opt_in_consent:
            return {"allowed": False, "reason": "unsupported_source_type"}
        if not opt_in_consent and source_type != "curated_public_bank":
            return {"allowed": False, "reason": "missing_opt_in_consent"}
        return {"allowed": True, "reason": "permitted"}


class InterviewPatternAggregator:
    """Anonymization and in-memory aggregation helpers."""

    _EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
    _PHONE_RE = re.compile(r"\b(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b")
    _URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
    _DIGITS_RE = re.compile(r"\b\d{6,}\b")

    @classmethod
    def anonymize_text(cls, text: str) -> str:
        # R6: shared recognizers (email, URL, IBAN, Luhn-checked cards, Verhoeff-checked Aadhaar, SSN, PAN, IP,
        # street addresses, phones), then any remaining 6+ digit run, as before.
        from app.core.pii import redact
        clean, _ = redact(text or "", digit_runs=True)
        return " ".join(clean.split()).strip()

    @classmethod
    def aggregate_patterns(
        cls,
        records: List[Dict[str, Any]],
        company: Optional[str] = None,
        role: Optional[str] = None,
        stage: Optional[str] = None,
    ) -> Dict[str, Any]:
        pattern_counts: Dict[str, int] = {}
        eligible_count = 0
        for rec in records:
            gov = InterviewIntelligenceGovernance.is_eligible_for_shared_intelligence(
                source_type=rec.get("source_type", "private_session"),
                opt_in_consent=bool(rec.get("opt_in_consent", False)),
                withdrawn=bool(rec.get("withdrawn", False)),
            )
            if not gov["allowed"]:
                continue
            eligible_count += 1
            topic = cls.anonymize_text(rec.get("topic") or rec.get("category") or "General")
            pattern_counts[topic] = pattern_counts.get(topic, 0) + 1
        return {
            "label": LABEL,
            "company_segment": company or "all",
            "role_segment": role or "all",
            "stage_segment": stage or "all",
            "source_count": eligible_count,
            "pattern_frequencies": pattern_counts,
            "freshness_ts": time.time(),
        }


# ── segments ────────────────────────────────────────────────────────────────────────────────────

def normalize_segment(value: Optional[str], limit: int = 120) -> str:
    v = " ".join((value or "").strip().lower().split())[:limit]
    return v or "all"


def normalize_company_segment(value: Optional[str], limit: int = 120) -> str:
    """Company segment: one key for every spelling of a company ("Infosys", "Infosys Limited", "INFOSYS LTD.",
    "Nestlé" / "Nestle"), so patterns contributed under one spelling are found under the others."""
    from app.services.company_directory import company_core
    return company_core(value)[:limit].strip() or "all"


async def company_segment(db, value: Optional[str]) -> str:
    """normalize_company_segment after resolving abbreviations through the company directory, so "TCS" and
    "Tata Consultancy Services" (or "L&T" and "Larsen & Toubro") are one segment. Without a directory match, the
    typed name is used. Stored segments are canonical already, and canonicalizing one again returns it unchanged."""
    if not (value or "").strip():
        return "all"
    try:
        from app.services.company_directory import canonical_company_name
        canonical = await canonical_company_name(db, value)
    except Exception as exc:          # directory unavailable: group by the typed name
        logger.warning("[Intel] company lookup failed (%s)", type(exc).__name__)
        canonical = None
    return normalize_company_segment(canonical or value)


def segment_key(company: str, role: str, stage: str) -> str:
    return hashlib.sha256(f"{company}|{role}|{stage}".encode("utf-8")).hexdigest()[:64]


def segments_for(company: Optional[str], role: Optional[str], stage: Optional[str]) -> List[Tuple[str, str, str]]:
    """The exact segment plus its roll-ups (company-wide, role-wide, everything)."""
    c, r, s = normalize_company_segment(company), normalize_segment(role), normalize_segment(stage, 60)
    out = {(c, r, s), (c, "all", "all"), ("all", r, "all"), ("all", "all", "all")}
    return sorted(out)


def classify_topic(question: str) -> str:
    try:
        from app.services.transcript_intelligence import transcript_engine
        label = transcript_engine.classify_multi_label_question(question).get("primary_label")
        return str(label or "general")[:120]
    except Exception:
        return "general"


# ── consent (durable) ───────────────────────────────────────────────────────────────────────────

def _consent_cache_key(user_id: str) -> str:
    return f"rm:privacy:consent:{user_id}"


async def get_consent(db, user_id: str) -> Dict[str, Any]:
    from app.db.models import IntelligenceConsent
    row = await db.get(IntelligenceConsent, str(user_id))
    status = row.status if row else "declined"
    return {"user_id": str(user_id), "opt_in_consent": status == "consented", "withdrawn": status == "withdrawn",
            "policy_version": row.policy_version if row else None}


async def set_consent(db, user_id: str, opt_in: bool, withdrawn: bool) -> Dict[str, Any]:
    """Postgres first (the record of truth), then the cache mirror. A failed DB write raises."""
    from app.db.models import IntelligenceConsent
    status = "withdrawn" if withdrawn else ("consented" if opt_in else "declined")
    row = await db.get(IntelligenceConsent, str(user_id))
    if row is None:
        row = IntelligenceConsent(user_id=str(user_id), status=status)
        db.add(row)
    row.status = status
    row.updated_at = datetime.utcnow()
    row.withdrawn_at = datetime.utcnow() if withdrawn else None
    await db.commit()
    try:
        from app.cache.redis import redis_cache
        await redis_cache.set_cached_item(_consent_cache_key(user_id), json.dumps(
            {"opt_in_consent": status == "consented", "withdrawn": withdrawn}), expire_seconds=86400)
    except Exception:
        pass
    return {"user_id": str(user_id), "opt_in_consent": status == "consented", "withdrawn": withdrawn}


# ── experiences ─────────────────────────────────────────────────────────────────────────────────

async def submit_experiences(db, user_id: str, questions: Iterable[str], company: Optional[str], role: Optional[str],
                             stage: Optional[str], session_id: Optional[str] = None) -> List[str]:
    """Store contributed questions (anonymized, pending) and queue processing. Requires consent now;
    the job checks it again before anything becomes shared."""
    from app.db.models import InterviewExperience
    consent = await get_consent(db, user_id)
    if not consent["opt_in_consent"]:
        raise PermissionError("consent_required")
    source_type = "consented_session" if session_id else "user_contributed"
    company_seg = await company_segment(db, company)
    ids: List[str] = []
    for q in list(questions)[:MAX_QUESTIONS_PER_SUBMISSION]:
        text = InterviewPatternAggregator.anonymize_text(str(q)[:MAX_QUESTION_CHARS])
        if len(text) < 8:
            continue
        exp = InterviewExperience(
            user_id=str(user_id), session_id=session_id, source_type=source_type,
            company=company_seg, role=normalize_segment(role), stage=normalize_segment(stage, 60),
            question_text=text, status="pending",
        )
        db.add(exp)
        await db.flush()
        ids.append(str(exp.id))
    await db.commit()
    from app.core.job_queue import job_queue
    for eid in ids:
        await job_queue.enqueue("interview_experience_process", {"experience_id": eid},
                                idempotency_key=f"intel:exp:{eid}", tenant_id=str(user_id))
    return ids


async def process_experience(experience_id: str) -> Dict[str, Any]:
    """Job `interview_experience_process` (LLD interview.experience.process). Idempotent: re-running it
    only recomputes the same patterns."""
    import uuid as _uuid
    from app.core.telemetry import metrics_registry
    from app.db import database
    from app.db.models import InterviewExperience
    if database.SessionLocal is None:
        raise RuntimeError("database not configured")
    async with database.SessionLocal() as db:
        exp = await db.get(InterviewExperience, _uuid.UUID(str(experience_id)))
        if exp is None:
            return {"status": "missing"}
        if exp.user_id:
            consent = await get_consent(db, exp.user_id)
            gov = InterviewIntelligenceGovernance.is_eligible_for_shared_intelligence(
                exp.source_type, consent["opt_in_consent"], consent["withdrawn"])
        else:
            gov = InterviewIntelligenceGovernance.is_eligible_for_shared_intelligence(exp.source_type, False)
        if not gov["allowed"]:
            exp.status, exp.skip_reason, exp.processed_at = "skipped", gov["reason"][:60], datetime.utcnow()
            await db.commit()
            metrics_registry.incr("intel.experiences_skipped_no_consent")
            return {"status": "skipped", "reason": gov["reason"]}
        # R9: person names (interviewers, colleagues) are removed before the text becomes shared. Contributed
        # questions are short, so this is a few ms once the model is loaded in the CPU child process.
        from app.services.shared_redaction import redact_shared
        clean, counts = await redact_shared(exp.question_text or "", digit_runs=True,
                                            keep=[exp.company or "", exp.role or ""])
        if counts.pop("NER_UNAVAILABLE", None):
            metrics_registry.incr("intel.pii_names_unchecked")
        exp.question_text = " ".join(clean.split()).strip()
        exp.topic = classify_topic(exp.question_text)
        exp.status, exp.skip_reason, exp.processed_at = "processed", None, datetime.utcnow()
        await db.commit()
        for seg in segments_for(exp.company, exp.role, exp.stage):
            await rebuild_segment(db, *seg)
        metrics_registry.incr("intel.experiences_processed")
        return {"status": "processed"}


async def rebuild_segment(db, company: str, role: str, stage: str) -> int:
    """Recompute one segment's patterns from the processed experiences that exist now."""
    from sqlalchemy import delete, select
    from app.db.models import InterviewExperience, InterviewQuestionPattern
    q = select(InterviewExperience).where(InterviewExperience.status == "processed")
    if company != "all":
        q = q.where(InterviewExperience.company == company)
    if role != "all":
        q = q.where(InterviewExperience.role == role)
    if stage != "all":
        q = q.where(InterviewExperience.stage == stage)
    rows = (await db.execute(q)).scalars().all()
    by_topic: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        t = by_topic.setdefault(r.topic or "general", {"contributors": set(), "example": r.question_text})
        t["contributors"].add(r.user_id or f"public:{r.id}")
    key = segment_key(company, role, stage)
    await db.execute(delete(InterviewQuestionPattern).where(InterviewQuestionPattern.segment_key == key))
    for topic, agg in by_topic.items():
        db.add(InterviewQuestionPattern(
            segment_key=key, company=company, role=role, stage=stage, topic=topic,
            source_count=len(agg["contributors"]), example_question=agg["example"], freshness_at=datetime.utcnow(),
        ))
    await db.commit()
    return len(by_topic)


async def get_patterns(db, company: Optional[str], role: Optional[str], stage: Optional[str]) -> Dict[str, Any]:
    from sqlalchemy import select
    from app.db.models import InterviewQuestionPattern
    c, r, s = await company_segment(db, company), normalize_segment(role), normalize_segment(stage, 60)
    rows = (await db.execute(select(InterviewQuestionPattern).where(
        InterviewQuestionPattern.segment_key == segment_key(c, r, s)))).scalars().all()
    shown = sorted((p for p in rows if p.source_count >= MIN_SOURCES), key=lambda p: -p.source_count)
    return {
        "label": LABEL, "company_segment": c, "role_segment": r, "stage_segment": s,
        "min_sources": MIN_SOURCES,
        "patterns": [{"topic": p.topic, "source_count": p.source_count, "example_question": p.example_question,
                      "freshness": p.freshness_at.isoformat() if p.freshness_at else None} for p in shown],
        "hidden_below_threshold": len(rows) - len(shown),
    }


async def regroup_companies(db) -> Dict[str, int]:
    """Re-resolve every stored experience's company through the directory (after a company import, "tcs" becomes
    "tata consultancy services") and rebuild all patterns, so earlier contributions join their company."""
    from sqlalchemy import delete, select, update
    from app.db.models import InterviewExperience, InterviewQuestionPattern
    changed = 0
    for (old,) in (await db.execute(select(InterviewExperience.company).distinct())).all():
        if not old or old == "all":
            continue
        new = await company_segment(db, old)
        if new != old:
            await db.execute(update(InterviewExperience).where(InterviewExperience.company == old).values(company=new))
            changed += 1
    await db.commit()
    rows = (await db.execute(select(InterviewExperience.company, InterviewExperience.role, InterviewExperience.stage)
                             .where(InterviewExperience.status == "processed").distinct())).all()
    segments = set()
    for c, r, st in rows:
        segments.update(segments_for(c, r, st))
    await db.execute(delete(InterviewQuestionPattern))
    await db.commit()
    for seg in sorted(segments):
        await rebuild_segment(db, *seg)
    return {"companies_regrouped": changed, "segments_rebuilt": len(segments)}


async def purge_user(db, user_id: str) -> int:
    """Withdrawal / deletion: remove the user's experiences and rebuild every segment they touched."""
    from sqlalchemy import delete, select
    from app.db.models import InterviewExperience
    rows = (await db.execute(select(InterviewExperience).where(InterviewExperience.user_id == str(user_id)))).scalars().all()
    if not rows:
        return 0
    touched = set()
    for r in rows:
        if r.status == "processed":
            touched.update(segments_for(r.company, r.role, r.stage))
    await db.execute(delete(InterviewExperience).where(InterviewExperience.user_id == str(user_id)))
    await db.commit()
    for seg in sorted(touched):
        await rebuild_segment(db, *seg)
    return len(rows)
