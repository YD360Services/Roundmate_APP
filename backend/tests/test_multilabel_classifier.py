"""Multi-label question taxonomy (LLD #30) and answer dimensions (LLD #31)."""
import pytest

from app.services.transcript_intelligence import transcript_engine


def _labels(q):
    return {lbl["label"] for lbl in transcript_engine.classify_multi_label_question(q)["labels"]}


@pytest.mark.parametrize("question,expected", [
    ("What is the difference between RANK and DENSE_RANK in SQL?", {"comparison", "conceptual", "technical"}),
    ("Design a notification system using Kafka and Redis", {"design", "technical"}),
    ("Tell me about a time you had a conflict with your team lead", {"experience_based", "behavioral"}),
    ("How would you debug a slow query in Snowflake?", {"exploratory", "debugging", "technical"}),
    ("Write a query to find the second highest salary", {"coding"}),
])
def test_questions_get_all_applicable_labels(question, expected):
    assert expected <= _labels(question)


def test_primary_label_is_most_confident_not_first_matched():
    res = transcript_engine.classify_multi_label_question("Have you used Redis? Explain eviction.")
    confs = [lbl["confidence"] for lbl in res["labels"]]
    assert confs == sorted(confs, reverse=True)
    # The primary is the most confident phrase-matched type; "technical" (Redis was named) is background only.
    assert res["primary_label"] == next(lbl["label"] for lbl in res["labels"] if lbl["label"] != "technical")
    assert res["primary_label"] == "experience_based"


def test_multiple_domains_and_word_boundaries():
    res = transcript_engine.classify_multi_label_question("Explain partition by in SQL and broadcast join in PySpark")
    domains = {d["domain"] for d in res["domains"]}
    assert {"SQL", "PySpark"} <= domains
    frank = transcript_engine.classify_multi_label_question("Frank asked about his career")
    assert "SQL" not in {d["domain"] for d in frank["domains"]}  # "rank" inside "Frank" must not match


def test_knowledge_question_without_experience_keeps_technical_dimension():
    dims = transcript_engine.classify_multi_label_question("How does Kafka guarantee ordering?")["answer_dimensions"]
    assert dims["technical_knowledge"] is True and dims["practical_experience"] is False


def test_analyze_reports_all_categories():
    out = transcript_engine.analyze("Explain window functions with partition by and a Spark dataframe")
    assert len(out["categories"]) >= 2 and out["category"] in out["categories"] + ["General Technical"]
