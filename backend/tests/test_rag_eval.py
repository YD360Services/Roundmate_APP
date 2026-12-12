"""R2: RAG evaluation. Metric correctness, dataset integrity, and the retrieval-quality regression gate.

The gate indexes the synthetic corpus (evals/rag/) with the app's own RAGService on SQLite, using the local
embedder (no provider calls), and fails if Recall@5, MRR or NDCG@5 of any retriever drops below
evals/rag/baseline.json by more than 0.02, or if another user's chunk is ever returned.
"""
import asyncio
import importlib.util
import json
import os

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("eval_rag", os.path.join(HERE, "scripts", "eval_rag.py"))
er = importlib.util.module_from_spec(spec)
spec.loader.exec_module(er)

R = {"a": 2, "b": 1}


def test_ranking_metrics_by_hand():
    ranked = [{"x"}, {"a"}, {"y"}, {"b"}, {"z"}]
    assert er.precision_at_k(ranked, R, 1) == 0.0
    assert er.precision_at_k(ranked, R, 5) == pytest.approx(0.4)
    assert er.recall_at_k(ranked, R, 3) == 0.5 and er.recall_at_k(ranked, R, 5) == 1.0
    assert er.hit_at_k(ranked, R, 1) == 0.0 and er.hit_at_k(ranked, R, 2) == 1.0
    assert er.reciprocal_rank(ranked, R) == 0.5
    assert er.reciprocal_rank([{"x"}], R) == 0.0
    # NDCG: gains 3 at rank 2 and 1 at rank 4; ideal is 3 at rank 1 and 1 at rank 2.
    import math
    dcg = 3 / math.log2(3) + 1 / math.log2(5)
    idcg = 3 / math.log2(2) + 1 / math.log2(3)
    assert er.ndcg_at_k(ranked, R, 5) == pytest.approx(dcg / idcg)
    assert er.ndcg_at_k([{"a"}, {"b"}], R, 5) == pytest.approx(1.0)
    # A passage counts once: a duplicate chunk of "a" adds nothing.
    assert er.ndcg_at_k([{"a"}, {"a"}, {"b"}], R, 3) < 1.0
    assert er.recall_at_k([], R, 5) == 0.0 and er.ndcg_at_k([], R, 5) == 0.0


def test_passage_matching_handles_prefixes_hyphenation_and_split_chunks():
    p1 = "Replicas apply changes later. A read after a write can be stale. Read your own writes from the primary."
    p2 = "Delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi."
    passages = {"p1": p1, "p2": p2}
    assert er.passages_in("[Data > Replicas] " + p1, passages) == {"p1"}
    assert er.passages_in("Replicas apply chan-\nges later. A read after a write can be stale.", passages) == {"p1"}
    assert er.passages_in("A read after a write can be stale.", passages) == set()   # 1 of 3 sentences
    assert er.passages_in(p2[10:100], passages) == {"p2"}       # a piece cut out of a passage
    assert er.passages_in("unrelated text", passages) == set()


def test_dataset_is_consistent():
    corpus = er.load_corpus()
    golden = er.load_golden()
    ids = [p["id"] for d in corpus["documents"] for p in d["passages"]]
    assert len(ids) == len(set(ids))
    other = {p["id"] for d in corpus["documents"] if d["owner"] == "other" for p in d["passages"]}
    assert other, "the corpus must include another user's documents to test isolation"
    assert len({g["id"] for g in golden}) == len(golden) >= 30
    for d in corpus["documents"]:                       # every labelled passage is placed exactly once
        if "layout" in d:
            placed = [ln[2:-2] for ln in d["layout"] if ln.startswith("{{")]
            text = er.document_text(d)
            for p in d["passages"]:
                assert placed.count(p["id"]) == 1 or er.passages_in(text, {p["id"]: p["text"]}), p["id"]
    for g in golden:
        assert g["relevant"] and set(g["relevant"]) <= set(ids) - other, g["id"]
        assert set(g["relevant"].values()) <= {1, 2} and 2 in g["relevant"].values(), g["id"]


def test_judge_parsing_is_strict():
    raw = '```json\n{"context_relevance": [2, 1, 0, 0], "claims": [{"claim": "a", "supported": true}, ' \
          '{"claim": "b", "supported": false}], "answer_relevance": 5}\n```'
    assert er.parse_judgement(raw, 4) == {"context_relevance": 0.375, "faithfulness": 0.5, "answer_relevance": 1.0}
    assert er.parse_judgement('{"context_relevance": [2], "claims": [], "answer_relevance": 1}', 1) == \
        {"context_relevance": 1.0, "faithfulness": 1.0, "answer_relevance": 0.0}
    assert er.parse_judgement("not json", 3) == {"context_relevance": None, "faithfulness": None,
                                                 "answer_relevance": None}
    assert er.parse_judgement('{"context_relevance": ["x"], "claims": "?", "answer_relevance": "5"}', 1) == \
        {"context_relevance": None, "faithfulness": None, "answer_relevance": None}


def test_judge_item_uses_two_calls_and_no_live_path():
    calls = []

    async def fake_llm(prompt, system_prompt, **kw):
        calls.append(kw)
        if kw.get("response_json"):
            return json.dumps({"context_relevance": [2, 0], "claims": [{"claim": "c", "supported": True}],
                               "answer_relevance": 4})
        return "Use idempotency keys."

    out = asyncio.run(er.judge_item("q?", ["ctx one", "ctx two"], fake_llm, model="m", judge_model="j"))
    assert out == {"answer": "Use idempotency keys.", "context_relevance": 0.5, "faithfulness": 1.0,
                   "answer_relevance": 0.75}
    assert [c.get("model") for c in calls] == ["m", "j"] and calls[1]["temperature"] == 0.0


def test_retrieval_quality_gate(tmp_path, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    report = asyncio.run(er.run_eval(db_path=str(tmp_path / "rag_eval.db")))
    assert report["embedding_model"].startswith("local:")
    with open(er.BASELINE, encoding="utf-8") as f:
        baseline = json.load(f)
    problems = er.compare_to_baseline(report, baseline, tolerance=0.02)
    assert not problems, "\n".join(problems)


def test_gate_catches_regressions_and_leaks():
    report = {"retrievers": {"fts": {"overall": {"recall@5": 0.5, "mrr": 0.9, "ndcg@5": 0.9}, "leaks": []},
                             "hybrid": {"overall": {"recall@5": 0.9, "mrr": 0.9, "ndcg@5": 0.9},
                                        "leaks": [{"query": "q1", "passages": ["other-resume"]}]}}}
    base = {"retrievers": {"fts": {"recall@5": 0.8, "mrr": 0.8, "ndcg@5": 0.8},
                           "hybrid": {"recall@5": 0.8, "mrr": 0.8, "ndcg@5": 0.8}}}
    problems = er.compare_to_baseline(report, base, 0.02)
    assert any("fts recall@5" in p for p in problems) and any("other user's" in p for p in problems)
    assert len(problems) == 2
