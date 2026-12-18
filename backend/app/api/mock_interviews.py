from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from typing import List, Dict, Optional, Any
import json
import re
import logging
import httpx
import asyncio
from typing import Callable

from app.services.ai_service import call_llm, failover_model_chain, record_model_outcome, LLMUnavailableError
from app.core.errors import APIException
from app.core.config import settings
from app.core.deps import get_current_user
from app.db.database import get_db
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.rate_limiter import rate_limit
from app.core.untrusted import DATA_REMINDER, DATA_RULE, fence
from app.db.models import User
from app.pipeline.mock_interview import COMPANY_FOCUS

# Every endpoint here spends provider credits (LLM / Deepgram TTS), so all of them require a signed-in user
# and share a per-user rate limit (TTS is called once per spoken interviewer line, hence the headroom).
router = APIRouter(dependencies=[Depends(get_current_user),
                                 Depends(rate_limit(max_requests=60, window_seconds=60, key_prefix="mock"))])
logger = logging.getLogger("roundmate.mock_interviews")

_TTS_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


class TTSRequest(BaseModel):
    text: str = Field(..., max_length=4000)   # one spoken question; billed per character
    model: str = "aura-asteria-en"

@router.post("/tts/speak")
async def tts_speak(req: TTSRequest):
    """Converts interview question text to human-like speech audio using Deepgram Aura TTS."""
    if not settings.DEEPGRAM_API_KEY:
        return Response(content=b"", status_code=400)
    if not _TTS_MODEL_RE.match(req.model or ""):
        return Response(content=b"", status_code=422)

    url = "https://api.deepgram.com/v1/speak"
    headers = {
        "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
        "Content-Type": "application/json"
    }
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(url, params={"model": req.model}, json={"text": req.text}, headers=headers)
            if resp.status_code == 200:
                return Response(content=resp.content, media_type="audio/mp3")
            else:
                logger.error(f"Deepgram TTS API error: status={resp.status_code}")
                # Never pass the provider's status through: a provider 401/403 (bad key) reached the web app as a
                # 401 and was read as "your sign-in is no longer valid". Any upstream failure is a 502.
                return Response(content=b"", status_code=502)
    except Exception as e:
        logger.error(f"Deepgram TTS request failed: {type(e).__name__}")
        return Response(content=b"", status_code=500)

class MockFeedbackRequest(BaseModel):
    company: str = "Amazon"
    role: str = "Senior Software Engineer"
    interview_type: str = "Mixed"
    question: str
    user_answer: str
    jd: str = ""
    history: List[Dict[str, str]] = []
    model: str = ""

class MockEvaluateRequest(BaseModel):
    company: str = "Target Company"
    role: str = "Software Engineer"
    interview_type: str = "Mixed"
    jd: str = ""
    history: List[Dict[str, str]] = []
    model: str = ""

class MockFirstQuestionRequest(BaseModel):
    company: str = "Target Company"
    role: str = "Software Engineer"
    interview_type: str = "Mixed"
    jd: str = ""
    model: str = ""

def _setup(req: Any) -> str:
    """Company, role, type and job description as fenced data (the job description is often pasted from a website)."""
    return fence("interview_setup", f"Target Company: {req.company}\nTarget Role: {req.role}\n"
                                    f"Interview Type: {req.interview_type}\nJob Description: {req.jd}")


def extract_json(text: str) -> Optional[dict]:
    """Helper to parse raw or markdown JSON safely."""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines[0].startswith("```json") or lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    
    # Direct parse
    try:
        return json.loads(cleaned)
    except Exception:
        pass

    # Regex search for outer curly braces
    try:
        match = re.search(r'\{[\s\S]*\}', cleaned)
        if match:
            return json.loads(match.group(0))
    except Exception:
        pass
    return None


def _bad_llm_output(what: str) -> APIException:
    """The model answered but not in the required shape: explicit retryable error, never invented content."""
    return APIException(
        status_code=502,
        title="Invalid AI Response",
        detail=f"The AI model returned an unusable {what}. Please retry.",
        error_code="LLM_BAD_OUTPUT",
        headers={"Retry-After": "2"},
    )


def _coerce_score(value: Any) -> Optional[int]:
    try:
        score = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return score if 0 <= score <= 100 else None


_ATTEMPT_TIMEOUT_S = 25.0


async def _generate_with_failover(
    prompt: str,
    system_prompt: str,
    requested_model: str,
    parse: Callable[[Optional[dict]], Optional[Dict[str, Any]]],
    what: str,
    task: str = "mock_eval",
) -> Dict[str, Any]:
    """Try the requested model, then the other configured providers, until one returns usable JSON.
    Every result is model-generated; nothing canned. All providers down -> 503 (LLMUnavailableError);
    providers answered but never in the required shape -> 502 LLM_BAD_OUTPUT."""
    got_response = False
    for model in failover_model_chain(requested_model, system_prompt, task=task):
        try:
            raw = await asyncio.wait_for(
                call_llm(prompt, system_prompt, model=model, response_json=True),
                timeout=_ATTEMPT_TIMEOUT_S,
            )
        except Exception as exc:  # provider down/timeout: try the next one
            record_model_outcome(model, ok=False, exc=exc)
            logger.warning(f"[mock] {what}: model={model} failed ({type(exc).__name__}); trying next provider")
            continue
        got_response = True
        parsed = parse(extract_json(raw))
        if parsed is not None:
            record_model_outcome(model, ok=True)
            return parsed
        logger.warning(f"[mock] {what}: model={model} returned unusable output; trying next provider")
    if got_response:
        raise _bad_llm_output(what)
    raise LLMUnavailableError("All configured LLM providers are unavailable")


async def _generate_with_agent(
    prompt: str,
    system_prompt: str,
    requested_model: str,
    parse: Callable[[Optional[dict]], Optional[Dict[str, Any]]],
    what: str,
    user: Any,
) -> Dict[str, Any]:
    """The interviewer agent: it can look up the company's interview patterns and the candidate's own background
    before it writes (app/services/agent.py). If no model manages a usable reply with tools, fall back to the
    plain generation above, which is still model-generated (never canned)."""
    from app.services.agent import AgentError, run_agent
    from app.services.mock_interviewer_tools import AGENT_GUIDANCE, mock_interviewer_tools
    user_id = getattr(user, "id", None)
    try:
        result = await run_agent(
            f"{system_prompt}\n\n{AGENT_GUIDANCE}", prompt, mock_interviewer_tools(user_id),
            model=requested_model or None, max_steps=3, timeout_s=_ATTEMPT_TIMEOUT_S * 2,
            accept=lambda text: parse(extract_json(text)) is not None, task="mock_question",
        )
    except AgentError:
        logger.warning(f"[mock] {what}: interviewer agent failed; using plain generation")
        return await _generate_with_failover(prompt, system_prompt, requested_model, parse, what, task="mock_question")
    parsed = parse(extract_json(result.text))
    assert parsed is not None  # accept() already checked it
    return parsed


def _parse_question(data: Optional[dict]) -> Optional[Dict[str, Any]]:
    q = (data or {}).get("question")
    return {"question": q.strip()} if isinstance(q, str) and q.strip() else None


def _parse_feedback(data: Optional[dict]) -> Optional[Dict[str, Any]]:
    d = data or {}
    score = _coerce_score(d.get("score"))
    fields = (d.get("feedback"), d.get("suggested_answer"), d.get("next_question"))
    if score is None or not all(isinstance(v, str) and v.strip() for v in fields):
        return None
    return {"score": score, "feedback": fields[0], "suggested_answer": fields[1], "next_question": fields[2]}


def _parse_evaluation(data: Optional[dict]) -> Optional[Dict[str, Any]]:
    d = data or {}
    score = _coerce_score(d.get("score"))
    summary = d.get("summary")
    if score is None or not isinstance(summary, str) or not summary.strip():
        return None
    return {"score": score, "summary": summary.strip()}


@router.post("/mock-interview/first-question")
async def mock_interview_first_question(req: MockFirstQuestionRequest, current_user: User = Depends(get_current_user),
                                        db: AsyncSession = Depends(get_db)):
    """Generates a dynamic, company and role-specific opening interview question using AI."""
    await _enforce_free_mock_limit(db, current_user, legacy=True)
    from app.services.company_directory import remember_user_company
    await remember_user_company(req.company)          # an unknown typed company joins the suggestions
    system_prompt = (
        "You are an expert executive interviewer conducting a live mock interview.\n"
        "Generate a natural, engaging, and professional opening question for the candidate tailored specifically to the target company, target role, and job description.\n"
        + COMPANY_FOCUS + "\n"
        "Return a JSON object with exactly one field:\n"
        "{\"question\": \"Your dynamic opening interview question here...\"}\n" + DATA_RULE
    )
    prompt = (
        f"{_setup(req)}\n\n"
        f"{DATA_REMINDER}\n\n"
        "Please generate a compelling opening question for this company and role."
    )
    # No canned opening question: fail over across providers, then 503/502.
    return await _generate_with_agent(prompt, system_prompt, req.model, _parse_question, "opening question", current_user)

@router.post("/mock-interview/feedback")
async def mock_interview_feedback(req: MockFeedbackRequest, current_user: User = Depends(get_current_user)):
    """Evaluates candidate response with real AI, returning dynamic score, constructive feedback, suggested model answer, and follow-up question."""
    system_prompt = (
        "You are an expert technical interviewer conducting a professional mock interview.\n"
        "Your goal is to evaluate the candidate's answer, score it dynamically from 0 to 100 based on STAR structure, technical depth, clarity, and metrics, provide a model suggested answer, and generate the next interview question.\n"
        "You must respond in JSON format with exactly four fields:\n"
        "1. \"score\": An integer between 0 and 100 representing the performance score for this answer.\n"
        "2. \"feedback\": Concise, structured, and constructive feedback on the candidate's answer (mentioning specific strengths and improvements).\n"
        "3. \"suggested_answer\": A high-quality model response demonstrating how a top candidate would answer this question using bold bullet points (**Heading:** explanation).\n"
        "4. \"next_question\": The next logical interview question, customized to the target company, target role, and the candidate's previous response.\n"
        + COMPANY_FOCUS + "\n"
        "Score and the suggested answer should also reflect what this company looks for in this role.\n\n"
        "Do NOT return markdown formatting like ```json. Just return a raw JSON string.\n" + DATA_RULE
    )

    history_str = "\n\n".join([f"Q: {h.get('question', '')}\nA: {h.get('answer', '')}" for h in req.history])
    
    prompt = (
        f"{_setup(req)}\n\n"
        f"Current Question:\n{fence('question', req.question)}\n"
        f"Candidate's Answer:\n{fence('candidate_answer', req.user_answer)}\n\n"
        f"Previous Interview Conversation History:\n{fence('interview_history', history_str)}\n\n"
        f"{DATA_REMINDER}\n\n"
        f"Please evaluate the candidate's answer and generate score, feedback, suggested_answer, and next_question in JSON format."
    )

    # No heuristic score or template suggested answer (it invented candidate experience and metrics).
    return await _generate_with_agent(prompt, system_prompt, req.model, _parse_feedback, "feedback", current_user)


@router.post("/mock-interview/evaluate")
async def mock_interview_evaluate(req: MockEvaluateRequest):
    """Calculates dynamic overall AI score and evaluation for a completed mock interview session."""
    if not req.history:
        raise APIException(
            status_code=422,
            title="Nothing To Evaluate",
            detail="No answered questions were recorded for this mock interview.",
            error_code="MOCK_EMPTY_HISTORY",
        )

    system_prompt = (
        "You are an executive technical interviewer evaluating a full mock interview session.\n"
        "Analyze the candidate's answers across all questions for technical depth, clarity, STAR structure, metrics, and alignment with the target role and what the target company looks for (as publicly known; never invent company facts).\n"
        "Return a JSON response with exactly two fields:\n"
        "1. \"score\": An overall performance score from 0 to 100.\n"
        "2. \"summary\": A brief 2-sentence summary of overall interview performance and main area for improvement.\n\n"
        "Do NOT return markdown like ```json. Just return raw JSON string.\n" + DATA_RULE
    )

    history_str = "\n\n".join([f"Q{i+1}: {h.get('question','')}\nA{i+1}: {h.get('answer','')}" for i, h in enumerate(req.history)])
    
    prompt = (
        f"{_setup(req)}\n\n"
        f"Interview Transcript:\n{fence('interview_history', history_str)}\n\n"
        f"{DATA_REMINDER}\n\n"
        f"Evaluate the session and return the score (0-100) and summary in JSON format."
    )

    return await _generate_with_failover(prompt, system_prompt, req.model, _parse_evaluation, "evaluation")


class NormalizeMemoriesRequest(BaseModel):
    role: str = "Software Engineer"
    company: str = "Target Company"
    history: List[Dict[str, Any]] = []

@router.post("/mock-interview/normalize-memories")
async def normalize_memories(req: NormalizeMemoriesRequest):
    """
    Normalizes a candidate's completed mock interview session into structured
    CandidateMemory items (STAR stories, metrics, key projects) before live interview.
    """
    from app.services.candidate_memory import CandidateMemoryStore
    items = CandidateMemoryStore.normalize_mock_qas(req.history, role=req.role, company=req.company)
    return {"memories": [item.model_dump() for item in items]}



# ---- R7 phase 2: server-side mock-interview state machine (behind MOCK_STATE_MACHINE_ENABLED) -------------------
# The endpoints above stay as they are for today's clients. These keep the interview on the server: the client
# sends only the candidate's answer and the version it last saw.

from fastapi import status as _status  # noqa: E402


def _parse_answer_eval(data: Optional[dict]) -> Optional[Dict[str, Any]]:
    d = data or {}
    score = _coerce_score(d.get("score"))
    feedback, suggested = d.get("feedback"), d.get("suggested_answer")
    if score is None or not isinstance(feedback, str) or not isinstance(suggested, str) \
            or not feedback.strip() or not suggested.strip():
        return None
    return {"score": score, "feedback": feedback.strip(), "suggested_answer": suggested.strip()}


def _state_machine_generator(user: Any):
    """Bind the state machine's generate() to the existing failover/agent helpers (rules-based routing)."""
    async def generate(kind: str, prompt: str, system_prompt: str, model: str) -> Dict[str, Any]:
        if kind == "question":
            return await _generate_with_agent(prompt, system_prompt, model, _parse_question, "question", user)
        if kind == "evaluation":
            return await _generate_with_failover(prompt, system_prompt, model, _parse_answer_eval, "evaluation")
        return await _generate_with_failover(prompt, system_prompt, model, _parse_evaluation, "summary",
                                             task="summary")
    return generate


def _require_state_machine() -> None:
    if not getattr(settings, "MOCK_STATE_MACHINE_ENABLED", False):
        raise HTTPException(status_code=404, detail="Not found")


class MockSessionStart(BaseModel):
    company: str = "Target Company"
    role: str = "Software Engineer"
    interview_type: str = "Mixed"
    jd: str = ""
    model: str = ""
    rounds: Optional[int] = None


class MockSessionAnswer(BaseModel):
    version: int
    answer: str


class MockSessionVersion(BaseModel):
    version: int


class MockHistoryItem(BaseModel):
    topic: str = ""
    question: Optional[str] = None
    answer: str = ""
    score: int
    feedback: str
    suggested_answer: str


class MockSummary(BaseModel):
    score: int
    summary: str


class MockSessionView(BaseModel):
    """The client's view of a server-side mock interview. `question` is set only while WAITING for an answer."""
    interview_id: str
    state: str                    # PLANNING | ASKING | WAITING | EVALUATING | ADAPT | SUMMARY | DONE
    version: int                  # send back with the next answer / retry / finish
    company: str
    role: str
    interview_type: str
    round: int
    rounds_total: int
    topic: Optional[str] = None
    question: Optional[str] = None
    history: List[MockHistoryItem] = []
    summary: Optional[MockSummary] = None


class MockAnswerEvaluation(BaseModel):
    score: int
    feedback: str
    suggested_answer: str
    decision: str                 # probe (follow-up on the same topic) | next | summary


class MockAnswerResponse(BaseModel):
    evaluation: MockAnswerEvaluation
    interview: MockSessionView


async def _owned_state(db: AsyncSession, interview_id: str, user: User):
    import uuid as _uuid
    from app.db.models import MockInterviewState
    try:
        iid = _uuid.UUID(interview_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Interview not found")
    row = await db.get(MockInterviewState, iid)
    # Ownership from the authenticated principal only (LLD #7); someone else's id looks like a missing one.
    if row is None or str(row.user_id) != str(user.id):
        raise HTTPException(status_code=404, detail="Interview not found")
    return row


def _conflict(exc: Exception) -> HTTPException:
    from app.pipeline.mock_interview import VersionConflict
    if isinstance(exc, VersionConflict):
        return HTTPException(status_code=_status.HTTP_409_CONFLICT,
                             detail="This interview has moved on; reload it and continue from the latest state.")
    return HTTPException(status_code=_status.HTTP_409_CONFLICT, detail=str(exc))


async def _enforce_free_mock_limit(db: AsyncSession, current_user: User, *, legacy: bool = False) -> None:
    from app.services import entitlements as ent
    if not (await ent.check_mock_start(db, current_user, legacy=legacy)).ok:
        raise HTTPException(status_code=402, detail=ent.MOCK_REFUSED_MESSAGE)


@router.post("/mock-interview/sessions", status_code=_status.HTTP_201_CREATED, response_model=MockSessionView)
async def mock_session_start(req: MockSessionStart, current_user: User = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db)):
    """PLANNING -> ASKING -> WAITING. Returns the interview with its first question."""
    _require_state_machine()
    await _enforce_free_mock_limit(db, current_user)
    from app.pipeline import mock_interview as sm
    from app.services.company_directory import remember_user_company
    await remember_user_company(req.company)          # an unknown typed company joins the suggestions
    row = await sm.start(db, str(current_user.id), company=req.company, role=req.role,
                         interview_type=req.interview_type, jd=req.jd, model=req.model,
                         generate=_state_machine_generator(current_user), rounds=req.rounds)
    return sm.view(row)


@router.get("/mock-interview/sessions/{interview_id}", response_model=MockSessionView)
async def mock_session_get(interview_id: str, current_user: User = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)):
    _require_state_machine()
    from app.pipeline import mock_interview as sm
    return sm.view(await _owned_state(db, interview_id, current_user))


@router.post("/mock-interview/sessions/{interview_id}/answer", response_model=MockAnswerResponse)
async def mock_session_answer(interview_id: str, req: MockSessionAnswer, current_user: User = Depends(get_current_user),
                              db: AsyncSession = Depends(get_db)):
    """WAITING -> EVALUATING -> ADAPT -> next question (or summary). 409 if `version` is stale."""
    _require_state_machine()
    from app.pipeline import mock_interview as sm
    row = await _owned_state(db, interview_id, current_user)
    try:
        result = await sm.answer(db, row, req.version, req.answer, _state_machine_generator(current_user))
    except (sm.VersionConflict, sm.InvalidTransition) as exc:
        raise _conflict(exc)
    # Dual-Loop: the next live answer should see this practice answer right away.
    from app.services.practice_memory import invalidate_practice_answers
    await invalidate_practice_answers(current_user.id)
    return {"evaluation": result, "interview": sm.view(row)}


@router.post("/mock-interview/sessions/{interview_id}/retry", response_model=MockSessionView)
async def mock_session_retry(interview_id: str, req: MockSessionVersion, current_user: User = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db)):
    """Ask again after a provider failure left the interview between questions."""
    _require_state_machine()
    from app.pipeline import mock_interview as sm
    row = await _owned_state(db, interview_id, current_user)
    try:
        await sm.resume_ask(db, row, req.version, _state_machine_generator(current_user))
    except (sm.VersionConflict, sm.InvalidTransition) as exc:
        raise _conflict(exc)
    return sm.view(row)


@router.post("/mock-interview/sessions/{interview_id}/finish", response_model=MockSessionView)
async def mock_session_finish(interview_id: str, req: MockSessionVersion, current_user: User = Depends(get_current_user),
                              db: AsyncSession = Depends(get_db)):
    """End early (or after the last round): SUMMARY -> DONE with an overall score."""
    _require_state_machine()
    from app.pipeline import mock_interview as sm
    row = await _owned_state(db, interview_id, current_user)
    try:
        await sm.finish(db, row, req.version, _state_machine_generator(current_user))
    except (sm.VersionConflict, sm.InvalidTransition) as exc:
        raise _conflict(exc)
    return sm.view(row)
