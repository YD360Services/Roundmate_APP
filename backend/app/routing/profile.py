"""Question profile for routing (target B.4): which kind of question this is and how hard, by rules only.

Built on transcript_intelligence.classify_multi_label_question (no LLM call). Its labels are folded into four
routing types, few enough that the golden set can measure each one:

    coding      coding, debugging
    design      design, exploratory
    behavioral  behavioral, experience_based, hr, opinion_based
    conceptual  conceptual, comparison, technical, clarification (and anything else)

A follow-up ("how do you use it?") takes the type of the question it follows, so it is routed like that one.
Returns labels only; the question text is never stored or logged here.
"""
from typing import Optional, Tuple

ANY = "any"
TYPES = ("coding", "design", "behavioral", "conceptual")
NORMAL, HIGH = "normal", "high"

_FOLD = {
    "coding": "coding", "debugging": "coding",
    "design": "design", "exploratory": "design",
    "behavioral": "behavioral", "experience_based": "behavioral", "hr": "behavioral", "opinion_based": "behavioral",
}
_LONG_QUESTION_WORDS = 25

# Strong wording the shared classifier misses (measured on the typed golden items: 34/48 before these rules).
# Checked before its labels, for routing only; transcript_intelligence itself is unchanged.
import re  # noqa: E402

_BEHAVIORAL = re.compile(
    r"\b(tell me about (a|an|the|your) (time|situation|moment|occasion|most|biggest|hardest|toughest|project you)"
    r"|describe (a|an) (time|situation|moment|occasion)|give (me )?an example of (a|an) (time|situation)"
    r"|have you ever|walk me through (a|an) (time|situation)"
    r"|how do you (handle|deal with|manage|approach) (a|an) (teammate|colleague|coworker|co-worker|manager"
    r"|conflict|disagreement|deadline|stakeholder|difficult)"
    r"|what would you do if (a|an|your) (teammate|colleague|manager|stakeholder)"
    r"|why do you want to (leave|join|work)|why (are you|did you) (leaving|leave)|why should we hire you"
    r"|where do you see yourself|what are your (greatest )?(strengths|weaknesses)|salary expectations?"
    r"|tell me about yourself|introduce yourself)\b")
_CODING = re.compile(
    r"\b(write (a|an) (function|program|method|class|query|script)|implement (a|an)? ?\w+ (function|algorithm|method)"
    r"|given (an?|two|the) (array|string|list|linked list|binary tree|tree|graph|matrix|integer|number)"
    r"|(array|list) of (integers|numbers|strings)|substring|subarray|subsequence"
    r"|(merge|reverse|invert|flatten|traverse|balance|sort)\w* (a |an |the |two |k )?(sorted )?(singly |doubly )?"
    r"(linked lists?|binary (search )?trees?)"
    r"|kth (largest|smallest)|anagrams?|palindromes?|two (numbers|sum)|shortest path|cycle in (a|an) \w* ?graph"
    r"|coin change|knapsack|dynamic programming|serialize and deserialize|time complexity|space complexity"
    r"|what is the complexity|big[- ]o|race condition|reverse (a|an|the) (string|list|array|linked list))\b")


def _wording_type(question: str) -> Optional[str]:
    low = (question or "").lower()
    if _BEHAVIORAL.search(low):
        return "behavioral"
    if _CODING.search(low):
        return "coding"
    return None


def _classify(question: str) -> Tuple[str, str, bool]:
    """(routing type, difficulty, is a follow-up by its own wording)."""
    from app.services.transcript_intelligence import transcript_engine as te
    result = te.classify_multi_label_question(question)
    labels = [lbl["label"] for lbl in result.get("labels", [])]
    # Most confident phrase-matched type; "technical" (a technology was named) only when nothing else matched.
    primary = next((lbl for lbl in labels if lbl not in ("follow_up", "technical")), "technical")
    norm = te.normalize(question)
    difficulty = te.estimate_difficulty(result.get("technologies") or [], te.detect_intent(norm),
                                        te.extract_keywords(norm))
    qtype = _wording_type(question) or _FOLD.get(primary, "conceptual")
    return qtype, difficulty, result.get("primary_label") == "follow_up"


def question_profile(question: str, previous_question: Optional[str] = None) -> Tuple[str, str]:
    """(question_type, complexity) for the router. Never raises: unknown input gives ("any", "normal")."""
    q = (question or "").strip()
    if not q:
        return ANY, NORMAL
    try:
        qtype, difficulty, followup = _classify(q)
        if previous_question and previous_question.strip() and previous_question.strip() != q:
            from app.services.context_orchestrator import context_orchestrator
            if followup or context_orchestrator.is_followup(q):
                qtype, prev_difficulty, _ = _classify(previous_question)
                if prev_difficulty == "Hard":
                    difficulty = "Hard"
        complexity = HIGH if (difficulty == "Hard" or qtype == "design"
                              or len(q.split()) >= _LONG_QUESTION_WORDS) else NORMAL
        return qtype, complexity
    except Exception:
        return ANY, NORMAL
