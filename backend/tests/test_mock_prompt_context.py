"""Every mock-interview prompt carries the session's company, role, interview type and job description, so the
questions, feedback and scores are tailored to them. No model calls: the generators are replaced and the prompts
they receive are checked."""
import asyncio
from types import SimpleNamespace

from app.api import mock_interviews as mi
from app.pipeline import mock_interview as sm
from app.services import company_directory

DETAILS = {"company": "Zeta Robotics", "role": "Firmware Engineer", "interview_type": "Technical",
           "jd": "Embedded C, RTOS, CAN bus"}


def _assert_details(prompt: str):
    assert "Target Company: Zeta Robotics" in prompt
    assert "Target Role: Firmware Engineer" in prompt
    assert "Interview Type: Technical" in prompt
    assert "Embedded C, RTOS, CAN bus" in prompt


def test_per_request_endpoints_put_all_details_in_the_prompt(monkeypatch):
    prompts, systems = [], []

    async def capture(prompt, system_prompt, *a, **k):
        prompts.append(prompt)
        systems.append(system_prompt)
        return {}

    async def no_record(_):
        return None
    monkeypatch.setattr(mi, "_generate_with_agent", capture)
    monkeypatch.setattr(mi, "_generate_with_failover", capture)
    monkeypatch.setattr(company_directory, "remember_user_company", no_record)
    user = SimpleNamespace(id=None)
    history = [{"question": "Q", "answer": "A"}]

    async def go():
        await mi.mock_interview_first_question(mi.MockFirstQuestionRequest(**DETAILS), user)
        await mi.mock_interview_feedback(mi.MockFeedbackRequest(**DETAILS, question="Q", user_answer="A"), user)
        await mi.mock_interview_evaluate(mi.MockEvaluateRequest(**DETAILS, history=history))
    asyncio.run(go())
    assert len(prompts) == 3
    for p in prompts:
        _assert_details(p)
    # opening question and feedback carry the full company-focus instructions; the final score judges against
    # what the company looks for
    assert sm.COMPANY_FOCUS in systems[0] and sm.COMPANY_FOCUS in systems[1]
    assert "what the target company looks for" in systems[2]


def test_state_machine_context_has_all_details():
    row = SimpleNamespace(company=DETAILS["company"], role=DETAILS["role"],
                          interview_type=DETAILS["interview_type"], jd=DETAILS["jd"])
    _assert_details(sm._context(row))
    # question, evaluation and summary prompts are all built on _context(row)
    import inspect
    src = inspect.getsource(sm)
    assert src.count("_context(row)") >= 3


def test_state_machine_prompts_are_company_specific():
    for system in (sm._QUESTION_SYSTEM, sm._PROBE_SYSTEM):
        assert sm.COMPANY_FOCUS in system
    assert "what this company looks for" in sm._EVAL_SYSTEM
    assert "this company's interview" in sm._SUMMARY_SYSTEM
    # guard rails: no invented company facts, no "the company really asks this" claims, placeholder fallback
    assert "never invent company facts" in sm.COMPANY_FOCUS
    assert "Never claim the company actually asks" in sm.COMPANY_FOCUS
    assert "Target Company" in sm.COMPANY_FOCUS
    from app.services.mock_interviewer_tools import AGENT_GUIDANCE
    assert AGENT_GUIDANCE.startswith("Before you write, call get_company_interview_patterns")
