import asyncio
import hashlib
import math
import logging
from typing import List, Tuple
from app.core.config import settings

logger = logging.getLogger("roundmate.embedding_service")

# Standard embedding vector dimension (compatible with OpenAI text-embedding-3-small and normalized Gemini embeddings)
DEFAULT_EMBEDDING_DIM = 768

# Every stored vector records which model produced it. Vectors from different models live in
# different spaces and must never be compared (the old code mixed OpenAI/Gemini/hash rows).
OPENAI_EMBED_MODEL = f"openai:text-embedding-3-small@{DEFAULT_EMBEDDING_DIM}"
GEMINI_EMBED_MODEL = f"gemini:text-embedding-004@{DEFAULT_EMBEDDING_DIM}"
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

class EmbeddingService:
    """
    Unified multi-provider embedding engine supporting OpenAI, Google GenAI,
    and zero-latency local fallback.
    """
    @classmethod
    def primary_model(cls) -> str:
        """The model a new embedding would use right now (first configured provider)."""
        if getattr(settings, "OPENAI_API_KEY", None):
            return OPENAI_EMBED_MODEL
        if getattr(settings, "GEMINI_API_KEY", None):
            return GEMINI_EMBED_MODEL
        return LOCAL_HASH_MODEL

    @classmethod
    async def embed_with_model(cls, text: str, model: str) -> List[float]:
        """Embed with one specific model. Raises on provider failure (no silent model switch)."""
        if model == OPENAI_EMBED_MODEL:
            import openai
            client = openai.AsyncOpenAI(api_key=settings.OPENAI_API_KEY, timeout=3.0)
            resp = await client.embeddings.create(
                model="text-embedding-3-small", input=text[:8000], dimensions=DEFAULT_EMBEDDING_DIM
            )
            return list(resp.data[0].embedding)
        if model == GEMINI_EMBED_MODEL:
            from app.services.ai_service import get_gemini_client
            client = get_gemini_client()
            if not client:
                raise RuntimeError("Gemini client unavailable")
            # The google-genai call is blocking; keep it off the event loop.
            result = await asyncio.to_thread(client.models.embed_content, model="text-embedding-004", contents=text[:8000])
            raw_vec = list(result.embeddings[0].values)
            return (raw_vec + [0.0] * DEFAULT_EMBEDDING_DIM)[:DEFAULT_EMBEDDING_DIM]
        if model == LOCAL_HASH_MODEL:
            return _deterministic_hash_vector(text, dim=DEFAULT_EMBEDDING_DIM)
        raise ValueError(f"Unknown embedding model {model!r}")

    @classmethod
    async def get_embedding_with_model(cls, text: str) -> Tuple[List[float], str]:
        """Best available embedding plus the model id that produced it."""
        if not text or not text.strip():
            return [0.0] * DEFAULT_EMBEDDING_DIM, LOCAL_HASH_MODEL
        for model in (OPENAI_EMBED_MODEL, GEMINI_EMBED_MODEL):
            if (model == OPENAI_EMBED_MODEL and not getattr(settings, "OPENAI_API_KEY", None)) or (
                model == GEMINI_EMBED_MODEL and not getattr(settings, "GEMINI_API_KEY", None)
            ):
                continue
            try:
                return await cls.embed_with_model(text, model), model
            except Exception as e:
                logger.debug(f"[EmbeddingService] {model} failed ({type(e).__name__}); trying next")
        return _deterministic_hash_vector(text, dim=DEFAULT_EMBEDDING_DIM), LOCAL_HASH_MODEL

    @classmethod
    async def get_embedding(cls, text: str) -> List[float]:
        return (await cls.get_embedding_with_model(text))[0]

    @classmethod
    async def get_batch_embeddings(cls, texts: List[str]) -> List[List[float]]:
        return [await cls.get_embedding(t) for t in texts]

    @classmethod
    async def get_batch_embeddings_with_model(cls, texts: List[str]) -> Tuple[List[List[float]], str]:
        """One model for the whole document so its chunks are mutually comparable."""
        if not texts:
            return [], cls.primary_model()
        first, model = await cls.get_embedding_with_model(texts[0])
        vectors = [first]
        for t in texts[1:]:
            try:
                vectors.append(await cls.embed_with_model(t, model) if t.strip() else [0.0] * DEFAULT_EMBEDDING_DIM)
            except Exception:
                # Provider died mid-document: re-embed the whole document locally rather than mix spaces.
                return [_deterministic_hash_vector(x) for x in texts], LOCAL_HASH_MODEL
        return vectors, model


embedding_service = EmbeddingService()
