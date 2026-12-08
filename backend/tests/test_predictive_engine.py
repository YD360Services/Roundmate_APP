"""LLD #24: predictive question detection. Real question starts only, the interviewer's own words (no canned
templates), incomplete questions held back, and a per-socket gate that sends a few previews per question."""
from app.services.predictive_engine import PreviewGate, normalize_question, predictive_engine, question_core

P = predictive_engine.predict_from_interim


def test_question_core_drops_lead_in_and_small_talk():
    assert question_core("Okay so um, can you explain Kafka partitions?") == "can you explain Kafka partitions?"
    assert question_core("That's a great answer. Next question, what is a CTE") == "what is a CTE"
    assert question_core("Thanks. So how would you design a URL shortener") == "how would you design a URL shortener"
    assert question_core("I can see your screen now") == ""          # "can" mid-sentence is not a question
    assert question_core("we'll find the room later") == ""
    assert question_core("Your Kafka setup had three brokers?") == "Your Kafka setup had three brokers?"


def test_prediction_keeps_the_interviewers_words_not_a_template():
    pred = P("so can you tell me how redis cache eviction works")
    assert pred["predicted"]
    assert pred["question"] == "Can you tell me how redis cache eviction works?"
    assert pred["topic_hint"]  # the template is kept only as a hint
    assert "Redis" in pred["detected_technologies"]


def test_incomplete_questions_stay_below_the_preview_threshold():
    for partial in ("what is the difference between", "can you explain the", "how would you design a",
                    "tell me about your"):
        assert P(partial)["confidence"] < 0.5, partial
    assert not P("I can see your screen now")["predicted"]
    assert not P("hello how")["predicted"]


def test_confidence_rises_as_the_question_completes():
    a = P("what is the difference between rank and dense rank")["confidence"]
    b = P("what is the difference between rank and dense rank", stable=True)["confidence"]
    c = P("what is the difference between rank and dense rank?")["confidence"]
    assert 0.5 <= a < b < c
    assert c >= 0.75 and P("what is the difference between rank and dense rank?")["complete"]


def test_normalize_question_matches_final_with_lead_in():
    assert normalize_question("Okay, so what is Kafka?") == normalize_question("What is Kafka?") == "what is kafka"
    assert normalize_question("just some words") == "just some words"


def _feed(gate, interims, step=0.25):
    sent, t = [], 0.0
    for text in interims:
        out = gate.consider(text, now=t)
        if out:
            sent.append(out)
        t += step
    return sent


def test_gate_sends_a_few_previews_per_question_not_one_per_interim():
    interims = [
        "okay so", "okay so can you", "okay so can you explain", "okay so can you explain how",
        "okay so can you explain how kafka", "okay so can you explain how kafka consumer",
        "okay so can you explain how kafka consumer groups", "okay so can you explain how kafka consumer groups work",
        "okay so can you explain how kafka consumer groups work", "okay so can you explain how kafka consumer groups work",
        "okay so can you explain how kafka consumer groups work", "okay so can you explain how kafka consumer groups work?",
    ]
    gate = PreviewGate()
    sent = _feed(gate, interims)
    assert 1 <= len(sent) <= 3
    assert sent[-1]["question"] == "Can you explain how kafka consumer groups work?"
    assert sent[-1]["confidence"] >= 0.75   # the complete question reaches provisional territory
    assert gate.suppressed >= 3


def test_gate_sends_completion_immediately_even_inside_the_interval():
    gate = PreviewGate(min_interval_s=10)
    assert gate.consider("what is a kafka consumer group", now=0.0)
    out = gate.consider("what is a kafka consumer group?", now=0.1)
    assert out and out["confidence"] >= 0.75


def test_gate_reset_starts_a_new_utterance():
    gate = PreviewGate()
    assert gate.consider("what is kafka partitioning?", now=0.0)
    assert gate.consider("what is kafka partitioning?", now=5.0) is None
    gate.reset()
    assert gate.consider("what is kafka partitioning?", now=5.1)


def test_small_talk_produces_no_previews():
    gate = PreviewGate()
    assert _feed(gate, ["I can hear you fine", "I can hear you fine thanks", "yeah my internet is okay today",
                        "we can start whenever you are ready"]) == []
