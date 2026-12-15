"""What the router knows about one LLM call. Built from call-site facts, never from prompt content."""
from dataclasses import dataclass
from typing import Optional, Tuple

# Tasks the router distinguishes. Latency budgets follow the LLD KPI (< 1.5 s first token for live answers).
LIVE_ANSWER = "live_answer"          # final live answer (REST stream or WebSocket); the only task that hedges
LIVE_PROVISIONAL = "live_provisional"  # predicted-question answer; must be fast, may be thrown away
SCREENSHOT = "screenshot"
MOCK_QUESTION = "mock_question"
MOCK_EVAL = "mock_eval"
SUMMARY = "summary"
GENERAL = "general"

TASKS = (LIVE_ANSWER, LIVE_PROVISIONAL, SCREENSHOT, MOCK_QUESTION, MOCK_EVAL, SUMMARY, GENERAL)

LATENCY_BUDGET_MS = {LIVE_ANSWER: 1500, LIVE_PROVISIONAL: 600, SCREENSHOT: 4000, MOCK_QUESTION: 4000,
                     MOCK_EVAL: 8000, SUMMARY: 8000, GENERAL: 8000}
HIGH_COMPLEXITY_BUDGET_FACTOR = 1.3

# How much price matters per task (0 = not at all). Live answers are latency- and quality-first.
COST_WEIGHT = {LIVE_ANSWER: 0.0, LIVE_PROVISIONAL: 0.05, SCREENSHOT: 0.0, MOCK_QUESTION: 0.1, MOCK_EVAL: 0.1,
               SUMMARY: 0.2, GENERAL: 0.1}


@dataclass(frozen=True)
class RouteFeatures:
    task: str
    requested_model: str = ""      # the model the user picked, resolved to a real API id ("" = auto)
    needs_vision: bool = False
    candidates: Tuple[str, ...] = ()  # resolved model ids the caller can use, in static preference order
    question_type: str = "any"     # routing.profile type: coding | design | behavioral | conceptual | any
    complexity: str = "normal"     # normal | high (a hard question may take a little longer to start)
    sticky_model: str = ""         # the model that answered this question's provisional answer (B.9)
    bucket_key: str = ""           # stable per session, picks the canary policy for a share of sessions (B.12)

    @property
    def latency_budget_ms(self) -> int:
        return LATENCY_BUDGET_MS.get(self.task, LATENCY_BUDGET_MS[GENERAL])

    @property
    def speed_budget_ms(self) -> int:
        """The budget the speed term is scored against: 1.3x for a hard question, where a better answer is worth
        a moment more. Hedging and SLOs still use latency_budget_ms."""
        return int(self.latency_budget_ms * (HIGH_COMPLEXITY_BUDGET_FACTOR if self.complexity == "high" else 1.0))

    @property
    def cost_weight(self) -> float:
        return COST_WEIGHT.get(self.task, COST_WEIGHT[GENERAL])


def task_from_prompt(system_prompt: str, requested: str = "") -> str:
    """Fallback when a caller doesn't pass a task: the same keyword rules resolve_model_by_task already uses.
    Only checks for marker words; the prompt itself is never stored or logged."""
    sys_lower = (system_prompt or "").lower()
    if "screenshot" in sys_lower or "screenshot" in (requested or "").lower():
        return SCREENSHOT
    if "candidate" in sys_lower or "interview" in sys_lower or "grammar" in sys_lower:
        return LIVE_ANSWER
    return GENERAL


@dataclass
class RouteContext:
    """What a live-answer caller knows beyond the task (target B.4/B.9/B.12), passed down to the router, and what
    comes back: the model that actually answered. Labels and ids only, never question text."""
    question_type: str = "any"
    complexity: str = "normal"
    sticky_model: str = ""
    bucket_key: str = ""
    model_used: str = ""                 # set once a model has produced its first token
    policy_version: str = ""             # set when the plan is made
    hedged: bool = False
    interrupted: bool = False            # the stream broke after its first token

    @classmethod
    def for_question(cls, question: str, previous_question: Optional[str] = None, session_id: Optional[str] = None,
                     sticky_model: str = "") -> "RouteContext":
        from app.core.config import settings
        from app.routing.profile import question_profile
        qtype, complexity = (question_profile(question, previous_question)
                             if getattr(settings, "ROUTING_QUESTION_AWARE", True) else ("any", "normal"))
        return cls(question_type=qtype, complexity=complexity, sticky_model=sticky_model or "",
                   bucket_key=str(session_id or ""))
