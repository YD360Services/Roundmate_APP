"""LLD non-negotiables 2 and 3 with no candidate background: the golden eval (#65) showed answers inventing
"In my last role at Acme Corp..." for 11 of 30 questions when the account had no resume."""
from app.services.prompt_builder import NO_BACKGROUND_RULE, build_system_prompt, has_candidate_background
from app.services.response_validator import ResponseValidator


def test_rule_added_only_without_background():
    assert NO_BACKGROUND_RULE in build_system_prompt("interview", has_candidate_background=False)
    assert NO_BACKGROUND_RULE in build_system_prompt("hr", has_candidate_background=False)
    assert NO_BACKGROUND_RULE not in build_system_prompt("interview")
    assert NO_BACKGROUND_RULE not in build_system_prompt("interview", has_candidate_background=True)
    # A stored introduction is the candidate's own text: no rule there.
    assert NO_BACKGROUND_RULE not in build_system_prompt("introduction", has_candidate_background=False)


def test_has_candidate_background():
    assert not has_candidate_background({})
    assert not has_candidate_background({"resume_context": "None loaded.", "knowledge_context": ""})
    assert has_candidate_background({"resume_context": "Backend engineer, 3 years of Python"})
    assert has_candidate_background({"knowledge_context": "Prepared answer: why I want this role"})
    assert has_candidate_background({"candidate_evidence": "[resume] Built a billing service"})


def test_validator_flags_the_phrasings_seen_in_the_eval():
    for text in (
        "In my last role at Acme Corp we sharded by region.",
        "Yes, I’ve built several GraphQL services.",
        "I led the incident response.",
        "at my current company the roadmap shifted",
        "When I was at a fintech we used Kafka.",
    ):
        assert not ResponseValidator.check_unsupported_first_person_claims(text, False)["valid"], text


def test_validator_allows_reasoning_in_first_person():
    for text in (
        "I'd start with a token bucket in Redis.",
        "The way I think about it, horizontal scaling adds machines.",
        "I haven't run that in production, but here's how it works.",
    ):
        assert ResponseValidator.check_unsupported_first_person_claims(text, False)["valid"], text
