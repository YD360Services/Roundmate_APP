"""Mock-interview state machine (R7 phase 2). Plain Python; the server owns the interview, not the client.

    PLANNING -> ASKING -> WAITING --(answer)--> EVALUATING -> ADAPT -> ASKING ... -> SUMMARY -> DONE

- PLANNING: topic plan from the interview type and role, by rules (no LLM call).
- ASKING: one LLM call (the interviewer agent, with its tools) writes the question for the current topic.
- WAITING: state saved; the HTTP request ends. The next request carries the candidate's answer.
- EVALUATING: one LLM call scores the answer (0-100) and writes feedback and a model answer.
- ADAPT (rules): weak answer (score < PROBE_BELOW) and no probe yet on this topic -> probe the same topic;
  otherwise next topic; no topics left -> SUMMARY.
- SUMMARY: one LLM call scores the whole interview.

Every transition is a compare-and-set on `version`: a stale or duplicate request gets VersionConflict, and the
row is never half-written. Generation is injected (`generate(kind, prompt, system, model)`), so this module never
imports the HTTP layer and tests run without a provider. Every question, score and summary is model-generated.
"""
import json
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.untrusted import DATA_REMINDER, DATA_RULE, fence
from app.db.models import MockInterviewState

PLANNING, ASKING, WAITING, EVALUATING, ADAPT, SUMMARY, DONE = (
    "PLANNING", "ASKING", "WAITING", "EVALUATING", "ADAPT", "SUMMARY", "DONE")
PROBE_BELOW = 60          # answers scoring under this get one follow-up on the same topic
MAX_PROBES = 1
MAX_HISTORY = 30          # Q/A items kept in the row
MAX_ANSWER_CHARS = 6000

Generate = Callable[[str, str, str, str], Awaitable[Dict[str, Any]]]   # (kind, prompt, system, model) -> parsed JSON

_PLANS: Dict[str, List[str]] = {
    "behavioral": ["introduction", "teamwork", "conflict", "ownership", "failure and learning", "leadership"],
    "technical": ["introduction", "core fundamentals", "a past project deep dive", "debugging", "trade-offs",
                  "testing and quality"],
    "system design": ["introduction", "requirements", "high-level design", "data model", "scaling",
                      "reliability"],
    "coding": ["introduction", "problem solving", "complexity", "edge cases", "code quality"],
    "hr": ["introduction", "motivation", "strengths and weaknesses", "career goals", "culture fit"],
    "mixed": ["introduction", "a past project deep dive", "core fundamentals", "teamwork", "trade-offs",
              "career goals"],
}


class VersionConflict(Exception):
    """The interview moved on since the client last saw it (duplicate submit, two tabs, a retry)."""


class InvalidTransition(Exception):
    def __init__(self, state: str, action: str):
        super().__init__(f"cannot {action} in state {state}")
        self.state, self.action = state, action


def plan_topics(interview_type: str, role: str, rounds: Optional[int] = None) -> List[str]:
    """Rules only. Senior/lead roles add a leadership/system-level topic; `rounds` trims the plan."""
    key = (interview_type or "mixed").strip().lower()
    key = next((k for k in _PLANS if k in key), "mixed")
    topics = list(_PLANS[key])
    r = (role or "").lower()
    if any(w in r for w in ("senior", "staff", "principal", "lead", "manager")) and key in ("mixed", "technical"):
        topics.insert(-1, "system-level design and mentoring")
    if rounds:
        topics = topics[:max(1, min(rounds, len(topics)))]
    return topics


def _history(row: MockInterviewState) -> List[Dict[str, Any]]:
    try:
        data = json.loads(row.history_json or "[]")
        return data if isinstance(data, list) else []
    except ValueError:
        return []


def view(row: MockInterviewState) -> Dict[str, Any]:
    """What the client sees. No internal prompts."""
    plan = json.loads(row.plan_json or "[]")
    return {
        "interview_id": str(row.interview_id), "state": row.state, "version": row.version,
        "company": row.company, "role": row.role, "interview_type": row.interview_type,
        "round": row.round, "rounds_total": len(plan), "topic": plan[row.round] if row.round < len(plan) else None,
        "question": row.current_question if row.state == WAITING else None,
        "history": _history(row),
        "summary": json.loads(row.summary_json) if row.summary_json else None,
    }


async def _transition(db: AsyncSession, row: MockInterviewState, expected_version: int, **values: Any) -> None:
    """Compare-and-set on version. Bumps version and updated_at; raises VersionConflict if someone else moved first."""
    values["version"] = expected_version + 1
    values["updated_at"] = datetime.utcnow()
    res = await db.execute(
        update(MockInterviewState)
        .where(MockInterviewState.interview_id == row.interview_id, MockInterviewState.version == expected_version)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if getattr(res, "rowcount", 0) != 1:
        await db.rollback()
        try:
            from app.core.telemetry import metrics_registry
            metrics_registry.incr("mock.version_conflict")
        except Exception:
            pass
        raise VersionConflict()
    await db.commit()
    await db.refresh(row)
    try:
        from app.core.telemetry import metrics_registry
        metrics_registry.incr("mock.transition")
    except Exception:
        pass


def _context(row: MockInterviewState) -> str:
    return fence("interview_setup", f"Target Company: {row.company}\nTarget Role: {row.role}\n"
                                    f"Interview Type: {row.interview_type}\nJob Description: {(row.jd or '')[:4000]}") + "\n"


# Shared by every mock prompt (state machine and the per-request endpoints): questions are about the target company,
# not a generic textbook interview. The model may use only what it confidently knows about the company; with an
# unknown or placeholder company it falls back to the role and job description and invents nothing.
COMPANY_FOCUS = (
    "Make this interview specific to the target company, not a generic textbook interview. Interview the way this "
    "company is known to interview: use what is publicly well known about it, such as its products and services, "
    "customers and business, scale and engineering challenges, tech stack, its stated values or leadership "
    "principles, and how it usually interviews for this role. Frame the question in that context (for example a "
    "scenario on one of its products, or a behavioral question tied to one of its values) and connect it to the "
    "role and job description. Avoid definition-style or 'what is X' questions. Use only facts you are confident are "
    "true about the company. If you are unsure, or the company is a placeholder such as 'Target Company', ground the "
    "question in the role and job description instead, and never invent company facts. Never claim the company "
    "actually asks this exact question.")

_QUESTION_SYSTEM = (
    "You are an interviewer at the target company running a live mock interview. Ask ONE question for the given "
    "topic (treat the topic as the theme of this round), building on the conversation so far. " + COMPANY_FOCUS +
    " Return JSON with exactly one field: {\"question\": \"...\"}. " + DATA_RULE)
_PROBE_SYSTEM = (
    "You are an interviewer at the target company running a live mock interview. The candidate's last answer was "
    "weak. Ask ONE follow-up question on the same topic that gives them a fair chance to show depth (ask for "
    "specifics, a concrete example, or the trade-off they skipped), in the company's context. " + COMPANY_FOCUS +
    " Return JSON with exactly one field: {\"question\": \"...\"}. " + DATA_RULE)
_EVAL_SYSTEM = (
    "You are an interviewer at the target company evaluating one answer in a mock interview. Score it 0-100 on "
    "structure, technical depth, clarity and evidence, and on how well it shows what this company looks for in this "
    "role (its values and bar, as publicly known; if unsure, the role and job description). The suggested answer "
    "should fit this company and role. Do not invent facts about the candidate or the company. Return JSON with "
    "exactly: {\"score\": int, \"feedback\": \"strengths and improvements\", \"suggested_answer\": \"how a strong "
    "candidate would answer\"}. " + DATA_RULE)
_SUMMARY_SYSTEM = (
    "You are a hiring manager at the target company evaluating a full mock interview. Judge readiness for this "
    "company's interview for this role. Return JSON with exactly: {\"score\": int 0-100, \"summary\": \"two "
    "sentences: overall performance for this company and the main thing to improve\"}. " + DATA_RULE)


def _transcript(history: List[Dict[str, Any]]) -> str:
    if not history:
        return ""
    return fence("interview_history", "\n\n".join(
        f"Q{i + 1} ({h.get('topic', '')}): {h.get('question', '')}\nA{i + 1}: {h.get('answer', '')}"
        for i, h in enumerate(history[-8:])))


async def _ask(db: AsyncSession, row: MockInterviewState, generate: Generate, probe: bool) -> None:
    """ASKING -> WAITING. On failure the row goes back to the state it came from (nothing half-written)."""
    plan = json.loads(row.plan_json)
    topic = plan[row.round]
    before = row.version
    await _transition(db, row, before, state=ASKING)
    prompt = (_context(row) + f"\nTopic: {topic}\n\nConversation so far:\n{_transcript(_history(row)) or '(none)'}"
              + f"\n\n{DATA_REMINDER}" + ("\n\nAsk a follow-up on this topic." if probe else "\n\nAsk the question for this topic."))
    try:
        out = await generate("question", prompt, _PROBE_SYSTEM if probe else _QUESTION_SYSTEM, row.model or "")
    except BaseException:
        await _transition(db, row, row.version, state=ADAPT if row.round or _history(row) else PLANNING)
        raise
    await _transition(db, row, row.version, state=WAITING, current_question=out["question"])


async def start(db: AsyncSession, user_id: str, *, company: str, role: str, interview_type: str, jd: str,
                model: str, generate: Generate, rounds: Optional[int] = None) -> MockInterviewState:
    row = MockInterviewState(user_id=uuid.UUID(str(user_id)), state=PLANNING, company=company[:255], role=role[:255],
                             interview_type=(interview_type or "Mixed")[:100], jd=(jd or "")[:20000],
                             model=(model or None), plan_json=json.dumps(plan_topics(interview_type, role, rounds)),
                             round=0, probes=0, history_json="[]", version=1)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    await _ask(db, row, generate, probe=False)
    return row


async def resume_ask(db: AsyncSession, row: MockInterviewState, version: int, generate: Generate) -> MockInterviewState:
    """Retry the question after a failed ASKING (row is back in PLANNING or ADAPT)."""
    if row.version != version:
        raise VersionConflict()
    if row.state not in (PLANNING, ADAPT):
        raise InvalidTransition(row.state, "ask")
    await _ask(db, row, generate, probe=row.probes > 0)
    return row


async def answer(db: AsyncSession, row: MockInterviewState, version: int, text: str,
                 generate: Generate) -> Dict[str, Any]:
    """WAITING -> EVALUATING -> ADAPT -> (ASKING -> WAITING | SUMMARY -> DONE). Returns this answer's evaluation."""
    if row.version != version:
        raise VersionConflict()
    if row.state != WAITING:
        raise InvalidTransition(row.state, "answer")
    text = (text or "").strip()[:MAX_ANSWER_CHARS]
    plan = json.loads(row.plan_json)
    topic = plan[row.round]
    await _transition(db, row, version, state=EVALUATING)
    prompt = (_context(row) + f"\nTopic: {topic}\nQuestion:\n{fence('question', row.current_question or '')}\n"
              f"Candidate's answer:\n{fence('candidate_answer', text)}\n\n"
              f"Earlier in this interview:\n{_transcript(_history(row)) or '(none)'}\n\n{DATA_REMINDER}")
    try:
        ev = await generate("evaluation", prompt, _EVAL_SYSTEM, row.model or "")
    except BaseException:
        await _transition(db, row, row.version, state=WAITING)      # the candidate can resubmit the same answer
        raise
    history = _history(row)
    history.append({"topic": topic, "question": row.current_question, "answer": text, "score": ev["score"],
                    "feedback": ev["feedback"], "suggested_answer": ev["suggested_answer"]})
    history = history[-MAX_HISTORY:]

    # ADAPT: rules only.
    if ev["score"] < PROBE_BELOW and row.probes < MAX_PROBES:
        next_round, probes, decision = row.round, row.probes + 1, "probe"
    else:
        next_round, probes, decision = row.round + 1, 0, "next"
    done = next_round >= len(plan)
    await _transition(db, row, row.version, state=ADAPT, history_json=json.dumps(history), round=min(next_round, len(plan)),
                      probes=probes, current_question=None)
    if done:
        await finish(db, row, row.version, generate)
        decision = "summary"
    else:
        await _ask(db, row, generate, probe=decision == "probe")
    return {"score": ev["score"], "feedback": ev["feedback"], "suggested_answer": ev["suggested_answer"],
            "decision": decision}


async def finish(db: AsyncSession, row: MockInterviewState, version: int, generate: Generate) -> MockInterviewState:
    """-> SUMMARY -> DONE. Allowed from WAITING or ADAPT (the candidate may end early)."""
    if row.version != version:
        raise VersionConflict()
    if row.state == DONE:
        return row
    if row.state not in (WAITING, ADAPT):
        raise InvalidTransition(row.state, "finish")
    history = _history(row)
    if not history:
        raise InvalidTransition(row.state, "finish without answers")
    came_from = row.state
    await _transition(db, row, version, state=SUMMARY)
    prompt = _context(row) + f"\nInterview transcript:\n{_transcript(history)}\n\n{DATA_REMINDER}"
    try:
        out = await generate("summary", prompt, _SUMMARY_SYSTEM, row.model or "")
    except BaseException:
        await _transition(db, row, row.version, state=came_from)
        raise
    await _transition(db, row, row.version, state=DONE, summary_json=json.dumps(
        {"score": out["score"], "summary": out["summary"]}), current_question=None)
    return row

