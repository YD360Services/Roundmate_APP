"""What the router knows about one LLM call. Built from call-site facts, never from prompt content."""
from dataclasses import dataclass
from typing import Tuple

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
# How much price matters per task (0 = not at all). Live answers are latency- and quality-first.
COST_WEIGHT = {LIVE_ANSWER: 0.0, LIVE_PROVISIONAL: 0.05, SCREENSHOT: 0.0, MOCK_QUESTION: 0.1, MOCK_EVAL: 0.1,
               SUMMARY: 0.2, GENERAL: 0.1}


@dataclass(frozen=True)
class RouteFeatures:
    task: str
    requested_model: str = ""      # the model the user picked, resolved to a real API id ("" = auto)
    needs_vision: bool = False
    candidates: Tuple[str, ...] = ()  # resolved model ids the caller can use, in static preference order

    @property
    def latency_budget_ms(self) -> int:
        return LATENCY_BUDGET_MS.get(self.task, LATENCY_BUDGET_MS[GENERAL])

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
