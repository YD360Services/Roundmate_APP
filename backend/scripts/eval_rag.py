"""RAG evaluation (R2): retrieval metrics on a labelled synthetic corpus, plus an optional offline LLM judge.

    # from Sutra-AI-APP/backend
    python scripts/eval_rag.py                      # retrieval metrics, offline (local hash embedder, no keys used)
    python scripts/eval_rag.py --real-embeddings    # embed with the configured provider (costs a few cents)
    python scripts/eval_rag.py --judge              # also generate answers and LLM-judge them (provider calls)
    python scripts/eval_rag.py --update-baseline    # write the offline numbers to evals/rag/baseline.json

What it does
  1. Indexes evals/rag/corpus.json into a fresh SQLite database with the app's own RAGService.index_document:
     the candidate's documents, a second user's documents, and shared public notes.
  2. Runs every query in evals/rag/retrieval_golden.jsonl through three retrievers, as the candidate with
     include_public on: vector (retrieve_relevant_chunks), keyword (retrieve_fts) and hybrid (RRF of both).
  3. Scores the top 5: Precision@K, Recall@K, Hit@K, MRR and NDCG@K (graded: 2 = answers it, 1 = partly
     relevant), overall and per query kind, plus retrieval latency. Any chunk of the other user's documents
     in a result is a tenant-isolation leak and fails the run.

The pytest gate (tests/test_rag_eval.py) runs step 1-3 offline and fails if a metric drops below
evals/rag/baseline.json by more than the tolerance. Every later RAG change (chunking, reranking, ...) must keep
or raise these numbers, so improvements are measured, not assumed.

--judge (offline / nightly only, never on the live path): for each query, generates an answer from the hybrid
context and asks a judge model, with a fixed JSON rubric, for three RAGAS-style scores: context relevance (are the
retrieved chunks about the question), faithfulness (share of the answer's claims the context supports) and
answer relevance (does it answer the question). RAGAS itself is not used: it depends on LangChain.

The corpus is synthetic, so reports may include its text; no real user data is involved.
"""
import argparse
import asyncio
import json
import math
import os
import sys
import tempfile
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVAL_DIR = os.path.join(BACKEND, "evals", "rag")
CORPUS = os.path.join(EVAL_DIR, "corpus.json")
GOLDEN = os.path.join(EVAL_DIR, "retrieval_golden.jsonl")
BASELINE = os.path.join(EVAL_DIR, "baseline.json")
K_VALUES = (1, 3, 5)
TOP_K = 5
RETRIEVERS = ("vector", "fts", "hybrid", "hybrid_fusion", "hybrid_fusion_t")
# Reranked variants of hybrid (R4): (RAG_RERANKER, RAG_RERANK_MIN_RELATIVE). "_t" = with the relative threshold.
RERANK_VARIANTS = {"hybrid": ("none", 0.0), "hybrid_fusion": ("fusion", 0.0), "hybrid_fusion_t": ("fusion", 0.6),
                   "hybrid_cross": ("cross-encoder", 0.0), "hybrid_cross_t": ("cross-encoder", 0.6)}
GATED = ("recall@5", "mrr", "ndcg@5")
CONTEXT_GATED = ("ctx_recall_primary", "ctx_precision")   # of "assembled@0.6", the default assembly


# ---------------------------------------------------------------- metrics (pure functions)
# A ranked result is a list of sets: the passage ids each retrieved chunk contains (usually one).

def _relevant_chunk(passages: Set[str], relevant: Dict[str, int]) -> bool:
    return any(p in relevant for p in passages)


def precision_at_k(ranked: Sequence[Set[str]], relevant: Dict[str, int], k: int) -> float:
    """Relevant chunks in the top k, divided by k (a short result list is penalised, as usual)."""
    return sum(1 for c in ranked[:k] if _relevant_chunk(c, relevant)) / float(k)


def recall_at_k(ranked: Sequence[Set[str]], relevant: Dict[str, int], k: int) -> float:
    """Share of the relevant passages that appear in the top k."""
    if not relevant:
        return 0.0
    found: Set[str] = set()
    for c in ranked[:k]:
        found |= c & set(relevant)
    return len(found) / float(len(relevant))


def hit_at_k(ranked: Sequence[Set[str]], relevant: Dict[str, int], k: int) -> float:
    return 1.0 if any(_relevant_chunk(c, relevant) for c in ranked[:k]) else 0.0


def reciprocal_rank(ranked: Sequence[Set[str]], relevant: Dict[str, int]) -> float:
    for i, c in enumerate(ranked):
        if _relevant_chunk(c, relevant):
            return 1.0 / (i + 1)
    return 0.0


def ndcg_at_k(ranked: Sequence[Set[str]], relevant: Dict[str, int], k: int) -> float:
    """Graded NDCG (gain 2^grade - 1). A passage counts once, at its first appearance."""
    seen: Set[str] = set()
    dcg = 0.0
    for i, c in enumerate(ranked[:k]):
        new = [p for p in c if p in relevant and p not in seen]
        seen.update(new)
        grade = max((relevant[p] for p in new), default=0)
        dcg += (2 ** grade - 1) / math.log2(i + 2)
    ideal = sorted(relevant.values(), reverse=True)[:k]
    idcg = sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def score_query(ranked: Sequence[Set[str]], relevant: Dict[str, int]) -> Dict[str, float]:
    # ctx_precision: share of what was returned that is relevant (what the prompt actually receives; a shorter,
    # cleaner list scores higher). returned: how many chunks came back.
    out = {"mrr": reciprocal_rank(ranked, relevant),
           "ctx_precision": (sum(1 for c in ranked if _relevant_chunk(c, relevant)) / len(ranked)) if ranked else 0.0,
           "returned": float(len(ranked))}
    for k in K_VALUES:
        out[f"precision@{k}"] = precision_at_k(ranked, relevant, k)
        out[f"recall@{k}"] = recall_at_k(ranked, relevant, k)
        out[f"hit@{k}"] = hit_at_k(ranked, relevant, k)
        out[f"ndcg@{k}"] = ndcg_at_k(ranked, relevant, k)
    return out


def mean_scores(rows: Iterable[Dict[str, float]]) -> Dict[str, float]:
    rows = list(rows)
    if not rows:
        return {}
    return {key: round(sum(r[key] for r in rows) / len(rows), 4) for key in rows[0]}


def pct(values: List[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return round(s[max(0, min(len(s) - 1, math.ceil(q * len(s)) - 1))], 2)


# ---------------------------------------------------------------- data

def load_corpus(path: str = CORPUS) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_golden(path: str = GOLDEN) -> List[Dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip() and not line.lstrip().startswith("#")]


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _clean(text: str) -> str:
    """Same normalisation for chunks and passages (Unicode, hyphenated line breaks, spaces), lower-cased."""
    from app.services.chunking import normalize_text
    return _norm(normalize_text(text or "")).lower()


def _passage_sentences(text: str) -> List[str]:
    import re
    return [s for s in re.split(r"(?<=[.!?:])\s+", _clean(text)) if len(s.split()) >= 3]


def passages_in(chunk_text: str, passages: Dict[str, Any]) -> Set[str]:
    """Which labelled passages a retrieved chunk carries. A passage counts when at least half of its sentences
    are in the chunk (so heading prefixes, overlap and merged lines don't matter), or when the chunk is a piece
    of at least 80 characters cut out of the passage."""
    import re
    c = _clean(chunk_text)
    body = re.sub(r"^\[[^\]]*\]\s*", "", c)
    out = set()
    for pid, t in passages.items():
        sents = _passage_sentences(t)
        if sents and sum(1 for s in sents if s in c) * 2 >= len(sents):
            out.add(pid)
        elif len(body) >= 80 and body in _clean(t):
            out.add(pid)
    return out


def document_text(doc: Dict[str, Any]) -> str:
    """The document as uploaded: its layout (headings, footers, '{{id}}' passages) or its passages."""
    texts = {p["id"]: p["text"] for p in doc["passages"]}
    if "layout" in doc:
        return "\n".join(texts[line[2:-2]] if line.startswith("{{") and line.endswith("}}") else line
                         for line in doc["layout"])
    return "\n\n".join(p["text"] for p in doc["passages"])


# ---------------------------------------------------------------- runner

def _offline_keys(settings: Any) -> None:
    """No provider calls: clear the embedding keys so the deterministic local embedder is used."""
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY"):
        setattr(settings, key, "")


async def run_eval(db_path: Optional[str] = None, real_embeddings: bool = False,
                   retrievers: Sequence[str] = RETRIEVERS, chunker: Optional[str] = None) -> Dict[str, Any]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.config import settings
    from app.db.database import Base
    from app.services.rag_service import RAGService

    if not real_embeddings:
        _offline_keys(settings)
    if chunker:
        settings.RAG_CHUNKER = chunker
    corpus = load_corpus()
    golden = load_golden()
    owners = {"candidate": str(uuid.uuid4()), "other": str(uuid.uuid4()), "public": None}
    passages = {p["id"]: p["text"] for d in corpus["documents"] for p in d["passages"]}
    other_ids = {p["id"] for d in corpus["documents"] if d["owner"] == "other" for p in d["passages"]}

    db_path = db_path or os.path.join(tempfile.mkdtemp(), "rag_eval.db")
    engine = create_async_engine("sqlite+aiosqlite:///" + db_path.replace("\\", "/"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    rag = RAGService()
    report: Dict[str, Any] = {"queries": len(golden), "passages": len(passages), "top_k": TOP_K,
                              "chunker": getattr(settings, "RAG_CHUNKER", "structured")}
    try:
        async with maker() as db:
            chunks = 0
            for d in corpus["documents"]:
                chunks += await rag.index_document(db, owners[d["owner"]], d["source_type"], d["source_id"],
                                                   document_text(d))
            report["chunks"] = chunks
            from app.db.models import SemanticEmbedding
            from sqlalchemy import select
            report["embedding_model"] = (await db.execute(select(SemanticEmbedding.embedding_model).where(SemanticEmbedding.embedding_model.is_not(None)).limit(1))).scalar()

            cand = owners["candidate"]
            calls = {
                "vector": lambda q: rag.retrieve_relevant_chunks(db, q, cand, top_k=TOP_K, min_similarity=0.0,
                                                                 include_public=True),
                "fts": lambda q: rag.retrieve_fts(db, q, cand, top_k=TOP_K, include_public=True),
            }

            def hybrid_variant(name: str):
                method, min_rel = RERANK_VARIANTS[name]

                async def call(q: str):
                    old = (settings.RAG_RERANKER, settings.RAG_RERANK_MIN_RELATIVE)
                    settings.RAG_RERANKER, settings.RAG_RERANK_MIN_RELATIVE = method, min_rel
                    try:
                        return await rag._retrieve_hybrid_uncached(db, q, cand, TOP_K, True, None)
                    finally:
                        settings.RAG_RERANKER, settings.RAG_RERANK_MIN_RELATIVE = old
                return call
            for name in RERANK_VARIANTS:
                calls[name] = hybrid_variant(name)
            report["retrievers"] = {}
            for name in retrievers:
                per_query, latencies, leaks = [], [], []
                for item in golden:
                    t0 = time.perf_counter()
                    hits = await calls[name](item["query"])
                    latencies.append((time.perf_counter() - t0) * 1000.0)
                    ranked = [passages_in(h.get("text", ""), passages) for h in hits]
                    leaked = sorted(set().union(*ranked) & other_ids) if ranked else []
                    if leaked:
                        leaks.append({"query": item["id"], "passages": leaked})
                    s = score_query(ranked, item["relevant"])
                    per_query.append({"id": item["id"], "kind": item.get("kind", ""), **s,
                                      "retrieved": [sorted(c) for c in ranked]})
                metric_keys = [k for k in per_query[0] if k not in ("id", "kind", "retrieved")]
                by_kind: Dict[str, Any] = {}
                for kind in sorted({r["kind"] for r in per_query}):
                    rows = [{k: r[k] for k in metric_keys} for r in per_query if r["kind"] == kind]
                    by_kind[kind] = {"n": len(rows), **mean_scores(rows)}
                report["retrievers"][name] = {
                    "overall": mean_scores({k: r[k] for k in metric_keys} for r in per_query),
                    "by_kind": by_kind,
                    "latency_ms": {"p50": pct(latencies, 0.5), "p95": pct(latencies, 0.95)},
                    "leaks": leaks,
                    "per_query": per_query,
                }
            # R5: what the prompt actually receives. "old": the top 3 hybrid hits formatted as before.
            # "assembled": 5 candidates -> dedupe, priority, parent expansion, packed to 500 tokens.
            from app.core.tokens import count_tokens
            from app.services.context_assembly import assemble
            cutoffs = (0.0, 0.5, 0.6, 0.7, 0.8)
            ctx_rows: Dict[str, List[Dict[str, float]]] = {"old_top3": [], **{f"assembled@{c}": [] for c in cutoffs}}
            for item in golden:
                rel = set(item["relevant"])
                hits = await calls["hybrid_fusion"](item["query"])
                old_text = rag.format_rag_context(hits[:3])
                parents = await rag.fetch_parents(db, hits, user_id=cand, include_public=True)
                texts = [("old_top3", old_text)] + [
                    (f"assembled@{c}", assemble(hits, budget_tokens=500, parents=parents, min_priority=c).text)
                    for c in cutoffs]
                for key, text in texts:
                    present = passages_in(text, passages) if text else set()
                    primary = {pid for pid, g in item["relevant"].items() if g == 2}
                    ctx_rows[key].append({
                        "ctx_recall": len(present & rel) / len(rel),
                        "ctx_recall_primary": len(present & primary) / len(primary),
                        "ctx_precision": (len(present & rel) / len(present)) if present else 0.0,
                        "tokens": float(count_tokens(text)),
                    })
            report["context"] = {k: mean_scores(v) for k, v in ctx_rows.items()}
    finally:
        await engine.dispose()
    return report


def compare_to_baseline(report: Dict[str, Any], baseline: Dict[str, Any], tolerance: float) -> List[str]:
    """Regressions as readable strings (empty = pass). Leaks always fail."""
    problems = []
    for name, r in report["retrievers"].items():
        if r["leaks"]:
            problems.append(f"{name}: other user's chunks retrieved: {r['leaks']}")
        base = baseline.get("retrievers", {}).get(name, {})
        for key in GATED:
            if key in base and r["overall"].get(key, 0.0) < base[key] - tolerance:
                problems.append(f"{name} {key} fell to {r['overall'][key]:.3f} (baseline {base[key]:.3f})")
    ctx = (report.get("context") or {}).get("assembled@0.6") or {}
    for key, value in (baseline.get("context") or {}).items():
        if key in ctx and ctx[key] < value - tolerance:
            problems.append(f"context {key} fell to {ctx[key]:.3f} (baseline {value:.3f})")
    return problems


def baseline_from(report: Dict[str, Any]) -> Dict[str, Any]:
    return {"_about": "Offline retrieval baseline (local hash embedder). Regenerate with "
                      "`python scripts/eval_rag.py --update-baseline` after a change that raises it.",
            "embedding_model": report.get("embedding_model"), "chunker": report.get("chunker"),
            "retrievers": {n: {k: r["overall"][k] for k in GATED} for n, r in report["retrievers"].items()},
            "context": {k: (report.get("context") or {}).get("assembled@0.6", {}).get(k)
                        for k in CONTEXT_GATED if (report.get("context") or {}).get("assembled@0.6")}}


# ---------------------------------------------------------------- LLM judge (offline only)

JUDGE_SYSTEM = (
    "You grade a retrieval-augmented answer. Reply with JSON only, no prose. Be strict and literal: a claim is "
    "supported only if the numbered context states it or it follows directly; general knowledge does not count."
)
JUDGE_PROMPT = """QUESTION:
{question}

CONTEXT (numbered):
{contexts}

ANSWER:
{answer}

Return exactly this JSON shape:
{{"context_relevance": [<one integer per context, in order: 2 = directly helps answer the question, 1 = related, 0 = unrelated>],
 "claims": [{{"claim": "<one factual claim from the answer, short>", "supported": <true|false>}}],
 "answer_relevance": <integer 1-5: 5 = fully answers the question, 1 = does not address it>}}"""

GEN_SYSTEM = (
    "You are helping a candidate in a live interview. Answer the question in natural spoken English, in under "
    "120 words, using only the context. If the context does not cover it, say so briefly. Do not invent facts."
)


def parse_judgement(raw: str, n_contexts: int) -> Dict[str, Optional[float]]:
    """Turn the judge's JSON into three 0-1 scores. Malformed parts give None rather than a guess."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start:end + 1]) if start >= 0 else {}
    except ValueError:
        data = {}
    out: Dict[str, Optional[float]] = {"context_relevance": None, "faithfulness": None, "answer_relevance": None}
    cr = data.get("context_relevance")
    if isinstance(cr, list) and cr and all(isinstance(x, (int, float)) for x in cr):
        vals = [max(0.0, min(2.0, float(x))) for x in cr[:n_contexts]]
        out["context_relevance"] = round(sum(vals) / (2.0 * len(vals)), 4)
    claims = data.get("claims")
    if isinstance(claims, list):
        flags = [c.get("supported") for c in claims if isinstance(c, dict) and isinstance(c.get("supported"), bool)]
        # An answer with no factual claims (e.g. "the context doesn't cover this") is trivially faithful.
        out["faithfulness"] = round(sum(flags) / len(flags), 4) if flags else (1.0 if claims == [] else None)
    ar = data.get("answer_relevance")
    if isinstance(ar, (int, float)):
        out["answer_relevance"] = round((max(1.0, min(5.0, float(ar))) - 1.0) / 4.0, 4)
    return out


async def judge_item(question: str, contexts: List[str], llm: Any, model: Optional[str] = None,
                     judge_model: Optional[str] = None) -> Dict[str, Any]:
    """llm(prompt, system_prompt, model=..., response_json=..., temperature=...) -> str, i.e. ai_service.call_llm."""
    ctx = "\n".join(f"[{i + 1}] {c}" for i, c in enumerate(contexts)) or "(none)"
    answer = await llm(f"CONTEXT:\n{ctx}\n\nQUESTION: {question}", GEN_SYSTEM, model=model, temperature=0.2)
    raw = await llm(JUDGE_PROMPT.format(question=question, contexts=ctx, answer=answer), JUDGE_SYSTEM,
                    model=judge_model, response_json=True, temperature=0.0)
    return {"answer": answer, **parse_judgement(raw, len(contexts))}


async def run_judge(model: Optional[str], judge_model: Optional[str], limit: Optional[int]) -> Dict[str, Any]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db.database import Base
    from app.services.ai_service import call_llm
    from app.services.rag_service import RAGService

    corpus = load_corpus()
    golden = load_golden()[:limit] if limit else load_golden()
    cand = str(uuid.uuid4())
    owners = {"candidate": cand, "other": str(uuid.uuid4()), "public": None}
    engine = create_async_engine("sqlite+aiosqlite:///" + os.path.join(tempfile.mkdtemp(), "j.db").replace("\\", "/"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    rag = RAGService()
    rows = []
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            for d in corpus["documents"]:
                await rag.index_document(db, owners[d["owner"]], d["source_type"], d["source_id"], document_text(d))

            async def llm(prompt, system_prompt, **kw):
                return await call_llm(prompt, system_prompt, throw_on_error=True, **kw)

            for item in golden:
                hits = await rag._retrieve_hybrid_uncached(db, item["query"], cand, TOP_K, True, None)
                r = await judge_item(item["query"], [h["text"] for h in hits], llm, model, judge_model)
                rows.append({"id": item["id"], "kind": item.get("kind", ""), **r})
                print(f"  {item['id']}: context {r['context_relevance']}, faithful {r['faithfulness']}, "
                      f"answer {r['answer_relevance']}", flush=True)
    finally:
        await engine.dispose()

    def avg(key: str) -> Optional[float]:
        vals = [r[key] for r in rows if r[key] is not None]
        return round(sum(vals) / len(vals), 4) if vals else None
    return {"n": len(rows), "context_relevance": avg("context_relevance"), "faithfulness": avg("faithfulness"),
            "answer_relevance": avg("answer_relevance"),
            "unparsed": sum(1 for r in rows if None in (r["context_relevance"], r["faithfulness"], r["answer_relevance"])),
            "per_query": rows}


# ---------------------------------------------------------------- CLI

def markdown(report: Dict[str, Any]) -> str:
    lines = [f"# RAG retrieval evaluation\n",
             f"{report['queries']} queries, {report['passages']} labelled passages, {report['chunks']} chunks "
             f"(chunker `{report.get('chunker')}`), embedding model `{report['embedding_model']}`, top {report['top_k']}.\n",
             "| Retriever | P@1 | P@3 | R@3 | R@5 | Hit@5 | MRR | NDCG@5 | Ctx precision | Returned | p50 / p95 ms | Leaks |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, r in report["retrievers"].items():
        o = r["overall"]
        lines.append(f"| {name} | {o['precision@1']:.2f} | {o['precision@3']:.2f} | {o['recall@3']:.2f} | "
                     f"{o['recall@5']:.2f} | {o['hit@5']:.2f} | {o['mrr']:.2f} | {o['ndcg@5']:.2f} | "
                     f"{o['ctx_precision']:.2f} | {o['returned']:.1f} | "
                     f"{r['latency_ms']['p50']} / {r['latency_ms']['p95']} | {len(r['leaks'])} |")
    lines += ["", "Recall@5 / MRR by query kind:", "",
              "| Kind | n | " + " | ".join(report["retrievers"]) + " |",
              "|---|---|" + "---|" * len(report["retrievers"])]
    first = next(iter(report["retrievers"].values()))
    for kind, v in first["by_kind"].items():
        cells = [f"{r['by_kind'][kind]['recall@5']:.2f} / {r['by_kind'][kind]['mrr']:.2f}"
                 for r in report["retrievers"].values()]
        lines.append(f"| {kind} | {v['n']} | " + " | ".join(cells) + " |")
    if "context" in report:
        lines += ["", "Context given to the model (R5):", "",
                  "| Context | Recall | Recall (direct answers) | Precision | Tokens |", "|---|---|---|---|---|"]
        for k, v in report["context"].items():
            lines.append(f"| {k} | {v['ctx_recall']:.2f} | {v['ctx_recall_primary']:.2f} | {v['ctx_precision']:.2f} | "
                         f"{v['tokens']:.0f} |")
    if "judge" in report:
        j = report["judge"]
        lines += ["", f"LLM judge ({j['n']} questions, hybrid context): context relevance {j['context_relevance']}, "
                      f"faithfulness {j['faithfulness']}, answer relevance {j['answer_relevance']}, "
                      f"unparsed {j['unparsed']}."]
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--real-embeddings", action="store_true", help="embed with the configured provider")
    ap.add_argument("--judge", action="store_true", help="also generate answers and LLM-judge them")
    ap.add_argument("--model", default=None, help="answer model for --judge (app default if omitted)")
    ap.add_argument("--judge-model", default=None, help="judge model for --judge (app default if omitted)")
    ap.add_argument("--limit", type=int, default=None, help="--judge: only the first N questions")
    ap.add_argument("--tolerance", type=float, default=0.02)
    ap.add_argument("--cross-encoder", default=None, metavar="MODEL_DIR",
                    help="also evaluate the ONNX cross-encoder reranker from this folder (model.onnx + tokenizer.json)")
    ap.add_argument("--chunker", choices=("structured", "legacy"), default=None,
                    help="override RAG_CHUNKER for this run (the baseline is the default chunker)")
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--out", default=os.path.join(EVAL_DIR, ".reports", time.strftime("rag-%Y%m%d-%H%M%S")))
    args = ap.parse_args()
    if args.update_baseline and args.real_embeddings:
        sys.exit("The baseline is the offline (local embedder) run; don't combine --update-baseline with --real-embeddings.")

    if args.update_baseline and args.chunker:
        sys.exit("The baseline uses the default chunker; don't combine --update-baseline with --chunker.")
    retrievers: Sequence[str] = RETRIEVERS
    if args.cross_encoder:
        from app.core.config import settings
        settings.RAG_RERANK_MODEL_DIR = args.cross_encoder
        retrievers = RETRIEVERS + ("hybrid_cross", "hybrid_cross_t")
    report = asyncio.run(run_eval(real_embeddings=args.real_embeddings, chunker=args.chunker,
                                  retrievers=retrievers))
    if args.judge:
        report["judge"] = asyncio.run(run_judge(args.model, args.judge_model, args.limit))
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out + ".json", "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1)
    md = markdown(report)
    with open(args.out + ".md", "w", encoding="utf-8") as f:
        f.write(md)
    print(md)
    print(f"Reports: {args.out}.json / .md")

    if args.update_baseline:
        with open(BASELINE, "w", encoding="utf-8") as f:
            json.dump(baseline_from(report), f, indent=1)
            f.write("\n")
        print(f"Baseline written: {BASELINE}")
    elif not args.real_embeddings and not args.chunker and os.path.exists(BASELINE):
        with open(BASELINE, encoding="utf-8") as f:
            problems = compare_to_baseline(report, json.load(f), args.tolerance)
        if problems:
            print("REGRESSIONS:\n  " + "\n  ".join(problems))
            sys.exit(1)
        print("No regression against the baseline.")


if __name__ == "__main__":
    sys.path.insert(0, BACKEND)
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///" + os.path.join(tempfile.mkdtemp(), "app.db").replace("\\", "/"))
    main()
