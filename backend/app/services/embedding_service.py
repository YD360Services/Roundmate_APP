import asyncio
import hashlib
import math
import logging
from typing import Dict, List, Optional, Sequence, Tuple
from app.core.config import settings

logger = logging.getLogger("roundmate.embedding_service")

# Standard embedding vector dimension (compatible with OpenAI text-embedding-3-small and normalized Gemini embeddings)
DEFAULT_EMBEDDING_DIM = 768

# Every stored vector records which model produced it. Vectors from different models live in
# different spaces and must never be compared (the old code mixed OpenAI/Gemini/hash rows).
OPENAI_EMBED_MODEL = f"openai:text-embedding-3-small@{DEFAULT_EMBEDDING_DIM}"
# text-embedding-004 was retired by Google (404 on embedContent); gemini-embedding-001 cut to 768 dims replaces it.
GEMINI_EMBED_MODEL = f"gemini:gemini-embedding-001@{DEFAULT_EMBEDDING_DIM}"
LOCAL_HASH_MODEL = f"local:hash-v2@{DEFAULT_EMBEDDING_DIM}"


def _stable_bucket(token: str, dim: int) -> int:
    # Python's hash() is salted per process, so the old vectors differed between web workers.
    return int.from_bytes(hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest(), "big") % dim

def cosine_similarity(v1: List[float], v2: List[float]) -> float:
    """Computes cosine similarity between two numeric vectors in [-1.0, 1.0]."""
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    dot_product = sum(a * b for a, b in zip(v1, v2))
    norm_a = math.sqrt(sum(a * a for a in v1))
    norm_b = math.sqrt(sum(b * b for b in v2))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot_product / (norm_a * norm_b)

def _deterministic_hash_vector(text: str, dim: int = DEFAULT_EMBEDDING_DIM) -> List[float]:
    """
    Ultra-fast, deterministic text-embedding generator for offline/local fallback.
    Uses n-gram feature hashing with uniform unit normalization.
    """
    clean_text = (text or "").lower().strip()
    words = clean_text.split()
    vec = [0.0] * dim
    if not words:
        return vec
    
    for i, word in enumerate(words):
        # Unigram hash
        h1 = _stable_bucket(word, dim)
        vec[h1] += 1.0
        # Bigram hash for phrase context
        if i < len(words) - 1:
            bigram = f"{word}_{words[i+1]}"
            h2 = _stable_bucket(bigram, dim)
            vec[h2] += 1.5

    # L2 normalize
    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0.0:
        vec = [round(x / norm, 6) for x in vec]
    return vec

EMBED_BATCH_SIZE = 64           # texts per provider request
EMBED_CONCURRENCY = 4           # provider requests in flight at once (per process)
EMBED_RETRIES = 3               # attempts per batch in background ingestion
EMBED_CACHE_TTL_S = 7 * 24 * 3600
_MAX_INPUT_CHARS = 8000
_embed_semaphore: Optional[asyncio.Semaphore] = None


class EmbeddingDimensionError(ValueError):
    """A provider returned a vector of the wrong size; it is rejected, never padded into the index."""


def _semaphore() -> asyncio.Semaphore:
    global _embed_semaphore
    if _embed_semaphore is None:
        _embed_semaphore = asyncio.Semaphore(EMBED_CONCURRENCY)
    return _embed_semaphore


def _cache_key(model: str, text: str) -> str:
    """Key holds a hash only, never the text. Normalized so whitespace and case changes still hit."""
    norm = " ".join((text or "").split()).lower()
    return "rm:emb:" + hashlib.sha256(f"{model}\x00{norm}".encode("utf-8")).hexdigest()[:40]


def _pack(vec: Sequence[float]) -> str:
    import base64
    from array import array
    return base64.b64encode(array("f", vec).tobytes()).decode("ascii")   # float32: about 4 KB, not 15 KB of JSON


def _unpack(raw: str) -> Optional[List[float]]:
    import base64
    from array import array
    try:
        arr = array("f")
        arr.frombytes(base64.b64decode(raw))
        vec = [float(x) for x in arr]
        return vec if len(vec) == DEFAULT_EMBEDDING_DIM else None
    except Exception:
        return None


async def _cache_get(model: str, texts: Sequence[str]) -> Dict[int, List[float]]:
    from app.cache.redis import redis_cache
    hits: Dict[int, List[float]] = {}
    for i, t in enumerate(texts):
        try:
            raw = await redis_cache.get_cached_item(_cache_key(model, t))
        except Exception:
            raw = None
        vec = _unpack(raw) if raw else None
        if vec is not None:
            hits[i] = vec
    return hits


async def _cache_put(model: str, texts: Sequence[str], vectors: Sequence[List[float]]) -> None:
    from app.cache.redis import redis_cache
    for t, v in zip(texts, vectors):
        try:
            await redis_cache.set_cached_item(_cache_key(model, t), _pack(v), EMBED_CACHE_TTL_S)
        except Exception:
            return   # cache down: embeddings still work, just uncached


def _check_dim(vectors: List[List[float]], model: str) -> List[List[float]]:
    for v in vectors:
        if len(v) != DEFAULT_EMBEDDING_DIM:
            raise EmbeddingDimensionError(f"{model} returned {len(v)} dims, expected {DEFAULT_EMBEDDING_DIM}")
    return vectors


def _unit(vec: List[float]) -> List[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm else vec


def _configured_models() -> List[str]:
    out = []
    if getattr(settings, "OPENAI_API_KEY", None):
        out.append(OPENAI_EMBED_MODEL)
    if getattr(settings, "GEMINI_API_KEY", None):
        out.append(GEMINI_EMBED_MODEL)
    return out


def _metric(name: str, value: Optional[float] = None) -> None:
    try:
        from app.core.telemetry import metrics_registry
        if value is None:
            metrics_registry.incr(name)
        else:
            metrics_registry.observe(name, value)
    except Exception:
        pass


class EmbeddingService:
    """
    Unified multi-provider embedding engine supporting OpenAI, Google GenAI,
    and zero-latency local fallback.
    """
    @classmethod
    def primary_model(cls) -> str:
        """The model a new embedding would use right now (first configured provider)."""
        models = _configured_models()
        return models[0] if models else LOCAL_HASH_MODEL

    @classmethod
    async def embed_many_with_model(cls, texts: List[str], model: str) -> List[List[float]]:
        """One provider request for up to EMBED_BATCH_SIZE texts. Raises on failure (no silent model switch)."""
        if not texts:
            return []
        if model == LOCAL_HASH_MODEL:
            return [_deterministic_hash_vector(t, dim=DEFAULT_EMBEDDING_DIM) for t in texts]
        inputs = [t[:_MAX_INPUT_CHARS] if t.strip() else " " for t in texts]
        async with _semaphore():
            if model == OPENAI_EMBED_MODEL:
                # The shared client keeps a warm connection pool: a new client per call meant a new TCP + TLS
                # handshake for every live question's embedding. with_options() reuses the same pool.
                from app.services.ai_service import get_openai_client
                shared = get_openai_client()
                if shared is None:
                    raise RuntimeError("OpenAI client unavailable")
                client = shared.with_options(timeout=10.0 if len(inputs) > 1 else 3.0, max_retries=0)
                resp = await client.embeddings.create(
                    model="text-embedding-3-small", input=inputs, dimensions=DEFAULT_EMBEDDING_DIM
                )
                ordered = sorted(resp.data, key=lambda d: d.index)
                return _check_dim([list(d.embedding) for d in ordered], model)
            if model == GEMINI_EMBED_MODEL:
                from app.services.ai_service import get_gemini_client
                client = get_gemini_client()
                if not client:
                    raise RuntimeError("Gemini client unavailable")
                # The google-genai call is blocking; keep it off the event loop.
                from google.genai import types as genai_types
                result = await asyncio.to_thread(
                    client.models.embed_content, model="gemini-embedding-001", contents=inputs,
                    config=genai_types.EmbedContentConfig(output_dimensionality=DEFAULT_EMBEDDING_DIM))
                # Shortened gemini-embedding-001 vectors are not unit length; normalise so cosine and dot agree.
                return _check_dim([_unit(list(e.values)) for e in result.embeddings], model)
        raise ValueError(f"Unknown embedding model {model!r}")

    @classmethod
    async def embed_with_model(cls, text: str, model: str) -> List[float]:
        """Embed one text with one specific model. Raises on provider failure (no silent model switch)."""
        return (await cls.embed_many_with_model([text], model))[0]

    @classmethod
    async def get_embedding_with_model(cls, text: str) -> Tuple[List[float], str]:
        """Best available embedding plus the model id that produced it. Used for live queries, so no retries:
        a failing provider is skipped straight away. Cached by (model, normalized text) hash."""
        if not text or not text.strip():
            return [0.0] * DEFAULT_EMBEDDING_DIM, LOCAL_HASH_MODEL
        for model in _configured_models():
            cached = await _cache_get(model, [text])
            if 0 in cached:
                _metric("cache.embedding_hit")
                return cached[0], model
            try:
                vec = await cls.embed_with_model(text, model)
            except Exception as e:
                logger.debug(f"[EmbeddingService] {model} failed ({type(e).__name__}); trying next")
                continue
            _metric("cache.embedding_miss")
            await _cache_put(model, [text], [vec])
            return vec, model
        return _deterministic_hash_vector(text, dim=DEFAULT_EMBEDDING_DIM), LOCAL_HASH_MODEL

    @classmethod
    async def get_embedding(cls, text: str) -> List[float]:
        return (await cls.get_embedding_with_model(text))[0]

    @classmethod
    async def get_batch_embeddings(cls, texts: List[str]) -> List[List[float]]:
        return (await cls.get_batch_embeddings_with_model(texts))[0]

    @classmethod
    async def _embed_all(cls, texts: List[str], model: str) -> List[List[float]]:
        """Every text with one model: cache first, then batched requests (concurrent, retried with jitter)."""
        from app.core.model_registry import ModelRegistry
        out: List[Optional[List[float]]] = [None] * len(texts)
        for i, v in (await _cache_get(model, texts)).items():
            out[i] = v
        todo = [i for i, v in enumerate(out) if v is None]
        batches = [todo[k:k + EMBED_BATCH_SIZE] for k in range(0, len(todo), EMBED_BATCH_SIZE)]

        async def run(idx: List[int]) -> None:
            last: Optional[BaseException] = None
            for attempt in range(EMBED_RETRIES):
                try:
                    vecs = await cls.embed_many_with_model([texts[i] for i in idx], model)
                    if len(vecs) != len(idx):
                        raise RuntimeError("provider returned a different number of vectors")
                    for i, v in zip(idx, vecs):
                        out[i] = v
                    await _cache_put(model, [texts[i] for i in idx], vecs)
                    return
                except EmbeddingDimensionError:
                    raise   # retrying won't change the size
                except Exception as exc:
                    last = exc
                    if attempt + 1 < EMBED_RETRIES:
                        await asyncio.sleep(ModelRegistry.compute_retry_delay_with_jitter(attempt))
            raise RuntimeError(f"{model} failed after {EMBED_RETRIES} attempts") from last

        await asyncio.gather(*(run(b) for b in batches))
        return [v for v in out if v is not None]

    @classmethod
    async def get_batch_embeddings_with_model(cls, texts: List[str]) -> Tuple[List[List[float]], str]:
        """One model for the whole document so its chunks are mutually comparable.
        Tries each configured provider for the whole document; only if all fail does it use the local
        embedder (still one model for every chunk, and keyword search keeps working)."""
        if not texts:
            return [], cls.primary_model()
        for model in _configured_models():
            try:
                vectors = await cls._embed_all(texts, model)
                if len(vectors) == len(texts):
                    return vectors, model
            except Exception as e:
                logger.warning(f"[EmbeddingService] {model} could not embed the document ({type(e).__name__}); "
                               f"trying the next provider")
        if _configured_models():
            _metric("rag.embedding_degraded")
        return [_deterministic_hash_vector(x) for x in texts], LOCAL_HASH_MODEL


embedding_service = EmbeddingService()
