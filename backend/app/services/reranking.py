"""Reranking (R4): reorder the hybrid candidates, drop weak ones, keep the top k.

    retrieve ~20 candidates (vector + keyword, fused) -> rerank -> relative threshold -> top k

Two rerankers, chosen by RAG_RERANKER (default "none" = the R1-R3 behaviour):

- "fusion": no model and no dependency. Scores each candidate on three signals:
    vector similarity (min-max normalised over the candidates), keyword coverage (share of the question's content
    words found in the chunk, with light stemming) and heading coverage (share found in its section path).
  A candidate that only keyword search found gets the lowest vector score among the vector hits: it was not in
  the vector top 20, so its similarity can be no higher than that. Fixed weights, not tuned on the eval set.
- "cross-encoder": a small ONNX cross-encoder (e.g. ms-marco-MiniLM-L-6-v2) read from RAG_RERANK_MODEL_DIR
  (model.onnx + tokenizer.json). Needs onnxruntime and tokenizers. If either the packages or the model files are
  missing, it falls back to "fusion" and counts rag.rerank_fallback.

The threshold is relative (score >= RAG_RERANK_MIN_RELATIVE x the best score), so it works the same for both
rerankers and never empties the list. It trims weak chunks out of the prompt: the LLM judge found only about a
quarter of the retrieved context relevant before this.
"""
import asyncio
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger("roundmate.rerank")

W_VECTOR, W_KEYWORD, W_HEADING = 0.65, 0.25, 0.10
MIN_SPREAD = 0.1
_WORD_RE = re.compile(r"[a-z0-9]+")
_STOP = {
    "the", "and", "for", "you", "your", "with", "what", "how", "why", "when", "who", "which", "are", "was", "were",
    "does", "did", "can", "could", "would", "should", "will", "have", "has", "had", "this", "that", "these",
    "those", "from", "into", "about", "tell", "me", "describe", "explain", "walk", "through", "time", "any",
    "ever", "there", "their", "them", "they", "use", "used", "using", "between", "versus", "instead", "of",
}


def _stem(w: str) -> str:
    """Light, consistent stemming: queue/queues -> queu, caching/cache -> cach, retries/retry -> retr."""
    for suf in ("ing", "ed", "ly"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        w = w[:-1]
    if w.endswith(("e", "y")) and len(w) > 3:
        w = w[:-1]
    return w


def content_terms(text: str) -> List[str]:
    out: List[str] = []
    for w in _WORD_RE.findall((text or "").lower()):
        if len(w) > 2 and w not in _STOP:
            s = _stem(w)
            if s not in out:
                out.append(s)
    return out


def _coverage(terms: Sequence[str], text: str) -> float:
    if not terms or not text:
        return 0.0
    have = set(content_terms(text))
    return sum(1 for t in terms if t in have) / len(terms)


def _body(c: Dict[str, Any]) -> str:
    text = c.get("text") or ""
    path = c.get("section_path")
    prefix = f"[{path}] " if path else ""
    return text[len(prefix):] if prefix and text.startswith(prefix) else text


def fusion_scores(query: str, candidates: List[Dict[str, Any]]) -> List[float]:
    terms = content_terms(query)
    vec = [c.get("vector_score") for c in candidates]
    known = [v for v in vec if isinstance(v, (int, float))]
    floor = min(known) if known else 0.0
    vals = [float(v) if isinstance(v, (int, float)) else floor for v in vec]
    lo, hi = min(vals), max(vals)
    # Normalise over at least MIN_SPREAD of cosine, so a near-tie (0.80 vs 0.79) stays a near-tie instead of
    # becoming the full 0..1 range and drowning out the keyword and heading signals.
    spread = max(hi - lo, MIN_SPREAD)
    out = []
    for c, v in zip(candidates, vals):
        v_norm = (v - lo) / spread if known else 0.0
        k = _coverage(terms, _body(c))
        h = _coverage(terms, c.get("section_path") or "")
        out.append(W_VECTOR * v_norm + W_KEYWORD * k + W_HEADING * h)
    return out


class _CrossEncoder:
    """Lazy ONNX cross-encoder. Loaded once, on first use, off the event loop."""

    def __init__(self, model_dir: str):
        self.model_dir = model_dir
        self._lock = threading.Lock()
        self._session: Any = None
        self._tokenizer: Any = None

    def available(self) -> bool:
        return bool(self.model_dir) and os.path.exists(os.path.join(self.model_dir, "model.onnx")) and \
            os.path.exists(os.path.join(self.model_dir, "tokenizer.json"))

    def _load(self) -> None:
        with self._lock:
            if self._session is not None:
                return
            import onnxruntime as ort                      # optional dependency, imported only when used
            from tokenizers import Tokenizer
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 1                   # one core: predictable latency next to the event loop
            opts.inter_op_num_threads = 1
            self._session = ort.InferenceSession(os.path.join(self.model_dir, "model.onnx"), opts,
                                                 providers=["CPUExecutionProvider"])
            tok = Tokenizer.from_file(os.path.join(self.model_dir, "tokenizer.json"))
            tok.enable_truncation(max_length=256)
            tok.enable_padding()
            self._tokenizer = tok

    def score(self, query: str, passages: List[str]) -> List[float]:
        import math

        import numpy as np
        self._load()
        enc = self._tokenizer.encode_batch([(query, p) for p in passages])
        feeds = {"input_ids": np.array([e.ids for e in enc], dtype=np.int64),
                 "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64)}
        names = {i.name for i in self._session.get_inputs()}
        if "token_type_ids" in names:
            feeds["token_type_ids"] = np.array([e.type_ids for e in enc], dtype=np.int64)
        logits = self._session.run(None, {k: v for k, v in feeds.items() if k in names})[0]
        return [1.0 / (1.0 + math.exp(-float(row[0] if hasattr(row, "__len__") else row))) for row in logits]


_cross: Optional[_CrossEncoder] = None


def _cross_encoder(model_dir: str) -> Optional[_CrossEncoder]:
    global _cross
    if _cross is None or _cross.model_dir != model_dir:
        _cross = _CrossEncoder(model_dir)
    if not _cross.available():
        return None
    try:
        import onnxruntime  # noqa: F401
        import tokenizers  # noqa: F401
    except ImportError:
        return None
    return _cross


async def rerank(query: str, candidates: List[Dict[str, Any]], top_k: int, method: str,
                 min_relative: float = 0.0, model_dir: str = "") -> List[Dict[str, Any]]:
    """Return at most top_k candidates, best first, each with a "rerank_score". No content is logged."""
    if not candidates:
        return []
    from app.core.telemetry import metrics_registry
    used = method
    scores: Optional[List[float]] = None
    if method == "cross-encoder":
        ce = _cross_encoder(model_dir)
        if ce is not None:
            try:
                # The full chunk text, heading path included: often only the heading names the topic.
                scores = await asyncio.to_thread(ce.score, query, [c.get("text") or "" for c in candidates])
            except Exception as e:
                logger.warning(f"[Rerank] cross-encoder failed ({type(e).__name__}); using fusion")
        if scores is None:
            used = "fusion"
            metrics_registry.incr("rag.rerank_fallback")
    if scores is None:
        scores = fusion_scores(query, candidates)
    ranked = sorted(zip(candidates, scores), key=lambda x: x[1], reverse=True)
    best = ranked[0][1]
    kept = [(c, s) for c, s in ranked if best <= 0 or s >= best * min_relative]
    out = []
    for c, s in kept[:top_k]:
        item = dict(c)
        item["rerank_score"] = round(float(s), 4)
        item["reranker"] = used
        out.append(item)
    return out
