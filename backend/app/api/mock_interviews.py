from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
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
from app.core.rate_limiter import rate_limit

# Every endpoint here spends provider credits (LLM / Deepgram TTS), so all of them require a signed-in user
# and share a per-user rate limit (TTS is called once per spoken interviewer line, hence the headroom).
router = APIRouter(dependencies=[Depends(get_current_user),
                                 Depends(rate_limit(max_requests=60, window_seconds=60, key_prefix="mock"))])
logger = logging.getLogger("roundmate.mock_interviews")

_TTS_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


class TTSRequest(BaseModel):
    text: str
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
                return Response(content=b"", status_code=resp.status_code)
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
    jd: str = ""
    history: List[Dict[str, str]] = []
    model: str = ""

class MockFirstQuestionRequest(BaseModel):
    company: str = "Target Company"
    role: str = "Software Engineer"
    interview_type: str = "Mixed"
    jd: str = ""
    model: str = ""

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
) -> Dict[str, Any]:
    """Try the requested model, then the other configured providers, until one returns usable JSON.
    Every result is model-generated; nothing canned. All providers down -> 503 (LLMUnavailableError);
    providers answered but never in the required shape -> 502 LLM_BAD_OUTPUT."""
    got_response = False
    for model in failover_model_chain(requested_model, system_prompt):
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
async def mock_interview_first_question(req: MockFirstQuestionRequest):
    """Generates a dynamic, company and role-specific opening interview question using AI."""
    system_prompt = (
        "You are an expert executive interviewer conducting a live mock interview.\n"
        "Generate a natural, engaging, and professional opening question for the candidate tailored specifically to the target company, target role, and job description.\n"
        "Return a JSON object with exactly one field:\n"
        "{\"question\": \"Your dynamic opening interview question here...\"}"
    )
    prompt = (
        f"Target Company: {req.company}\n"
        f"Target Role: {req.role}\n"
        f"Interview Type: {req.interview_type}\n"
        f"Job Description: {req.jd}\n\n"
        "Please generate a compelling opening question tailored for this specific role."
    )
    # No canned opening question: fail over across providers, then 503/502.
    return await _generate_with_failover(prompt, system_prompt, req.model, _parse_question, "opening question")

@router.post("/mock-interview/feedback")
async def mock_interview_feedback(req: MockFeedbackRequest):
    """Evaluates candidate response with real AI, returning dynamic score, constructive feedback, suggested model answer, and follow-up question."""
    system_prompt = (
        "You are an expert technical interviewer conducting a professional mock interview.\n"
        "Your goal is to evaluate the candidate's answer, score it dynamically from 0 to 100 based on STAR structure, technical depth, clarity, and metrics, provide a model suggested answer, and generate the next interview question.\n"
        "You must respond in JSON format with exactly four fields:\n"
        "1. \"score\": An integer between 0 and 100 representing the performance score for this answer.\n"
        "2. \"feedback\": Concise, structured, and constructive feedback on the candidate's answer (mentioning specific strengths and improvements).\n"
        "3. \"suggested_answer\": A high-quality model response demonstrating how a top candidate would answer this question using bold bullet points (**Heading:** explanation).\n"
        "4. \"next_question\": The next logical interview question, customized to the target company, target role, and the candidate's previous response.\n\n"
        "Do NOT return markdown formatting like ```json. Just return a raw JSON string."
    )

    history_str = "\n\n".join([f"Q: {h.get('question', '')}\nA: {h.get('answer', '')}" for h in req.history])
    
    prompt = (
        f"Target Company: {req.company}\n"
        f"Target Role: {req.role}\n"
        f"Interview Type: {req.interview_type}\n"
        f"Job Description: {req.jd}\n\n"
        f"Current Question: {req.question}\n"
        f"Candidate's Answer: {req.user_answer}\n\n"
        f"Previous Interview Conversation History:\n{history_str}\n\n"
        f"Please evaluate the candidate's answer and generate score, feedback, suggested_answer, and next_question in JSON format."
    )

    # No heuristic score or template suggested answer (it invented candidate experience and metrics).
    return await _generate_with_failover(prompt, system_prompt, req.model, _parse_feedback, "feedback")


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
        "Analyze the candidate's answers across all questions for technical depth, clarity, STAR structure, metrics, and alignment with the target role.\n"
        "Return a JSON response with exactly two fields:\n"
        "1. \"score\": An overall performance score from 0 to 100.\n"
        "2. \"summary\": A brief 2-sentence summary of overall interview performance and main area for improvement.\n\n"
        "Do NOT return markdown like ```json. Just return raw JSON string."
    )

    history_str = "\n\n".join([f"Q{i+1}: {h.get('question','')}\nA{i+1}: {h.get('answer','')}" for i, h in enumerate(req.history)])
    
    prompt = (
        f"Target Role: {req.role}\n"
        f"Target Company: {req.company}\n"
        f"Job Description: {req.jd}\n\n"
        f"Interview Transcript:\n{history_str}\n\n"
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

