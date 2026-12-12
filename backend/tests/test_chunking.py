"""R3: normalisation, noise removal, structure-aware token chunking, parent-child rows and dedupe."""
import asyncio
import json
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tokens import count_tokens
from app.db.database import Base
from app.db.models import SemanticEmbedding
from app.services import chunking as ck
from app.services.rag_service import RAGService


def test_normalize_text():
    raw = "Senior  engineer\r\n• Built the ledger on Post-\ngreSQL\n▪ ﬁne-tuned\x07 models\n\n\n\nEnd"
    out = ck.normalize_text(raw)
    assert out == "Senior engineer\n- Built the ledger on PostgreSQL\n- fine-tuned models\n\nEnd"
    assert ck.normalize_text("well-known") == "well-known"          # a real hyphen stays
    assert ck.normalize_text("") == ""


def test_remove_noise_drops_page_numbers_and_running_footers_only():
    text = "\n".join([
        "EXPERIENCE", "Did a thing.", "Meera Iyer - Resume - Page 1 of 3", "",
        "- Python", "Did another thing.", "Meera Iyer - Resume - Page 2 of 3", "",
        "- Python", "Third thing.", "Meera Iyer - Resume - Page 3 of 3", "7", "- 8 -",
    ])
    out = ck.remove_noise(text)
    assert "Resume - Page" not in out and "\n7" not in out and "- 8 -" not in out
    assert out.count("- Python") == 2 and "EXPERIENCE" in out and "Third thing." in out


def test_sections_keep_the_heading_path():
    text = "# Handbook\n\n## Queues\n\n### Backpressure\nBound the queue.\n\n## Security\nRotate secrets.\n" \
           "EXPERIENCE\nNorthwind.\nPayments work:\nLedger rebuild."
    secs = [(" > ".join(s.path), s.text) for s in ck.split_sections(text)]
    assert secs == [("Handbook > Queues > Backpressure", "Bound the queue."),
                    ("Handbook > Security", "Rotate secrets."),
                    ("Experience", "Northwind."),
                    ("Experience > Payments work", "Ledger rebuild.")]
    assert not ck._is_heading("- SQL")[0] and not ck._is_heading("This is a normal sentence that ends.")[0]


def test_chunks_respect_the_token_budget_and_paragraphs():
    para = " ".join(f"Sentence number {i} explains one more detail of the payment ledger design." for i in range(40))
    doc = ck.chunk_document("## Ledger\n" + para + "\n\nA second, separate paragraph about the on-call rotation and "
                            "how pages were reduced from twelve to three every week.")
    bodies = [c.body for c in doc.chunks]
    assert len(bodies) >= 4
    assert all(count_tokens(b) <= ck.CHILD_MAX_TOKENS + ck.CHILD_OVERLAP_TOKENS + 5 for b in bodies)
    assert all(c.text.startswith("[Ledger] ") for c in doc.chunks)
    # Overlap inside the long paragraph: each later piece starts with the previous piece's last sentence...
    assert bodies[1].split(". ")[0] in bodies[0]
    # ...but never across paragraphs: the separate paragraph is its own chunk, with nothing carried over.
    assert bodies[-1].startswith("A second, separate paragraph")


def test_small_paragraphs_merge_and_duplicates_drop():
    doc = ck.chunk_document("Short one.\n\nShort two.\n\nShort one.\n\n" + "A longer paragraph with enough words "
                            "to stand on its own as a chunk of text about consistent hashing and rings. " * 2)
    texts = [c.body for c in doc.chunks]
    assert texts[0].startswith("Short one.\nShort two.")
    assert len(set(c.content_hash for c in doc.chunks)) == len(doc.chunks)
    assert ck.content_hash("A  b\nC") == ck.content_hash("a b c")


@pytest.fixture
def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r3.db'}")

    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(setup())
    return async_sessionmaker(engine, expire_on_commit=False)


def _offline(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "RAG_CHUNKER", "structured")


LONG_SECTION = "## Ledger\n" + "\n\n".join(
    " ".join(f"Paragraph {p} sentence {i} covers settlement batching, retries and audit trails." for i in range(9))
    for p in range(3))


def test_index_stores_children_with_parents_and_only_children_are_searched(db, monkeypatch):
    _offline(monkeypatch)
    rag = RAGService()
    user = str(uuid.uuid4())

    async def run():
        async with db() as s:
            n = await rag.index_document(s, user, "knowledge", "doc-1", LONG_SECTION, {"checksum": "x"})
            rows = (await s.execute(select(SemanticEmbedding))).scalars().all()
            hits = await rag.retrieve_fts(s, "settlement batching audit", user, top_k=10)
            parents = await rag.fetch_parents(s, hits, user_id=user)
            other = await rag.fetch_parents(s, hits, user_id=str(uuid.uuid4()))
            return n, rows, hits, parents, other
    n, rows, hits, parents, other = asyncio.run(run())
    children = [r for r in rows if r.chunk_level == "child"]
    parent_rows = [r for r in rows if r.chunk_level == "parent"]
    assert n == len(children) >= 2 and len(parent_rows) == 1
    assert all(c.parent_id == parent_rows[0].id and c.section_path == "Ledger" for c in children)
    assert parent_rows[0].embedding_model is None and json.loads(parent_rows[0].metadata_json)["chunker"] == "structured-v1"
    assert hits and all(h["parent_id"] == str(parent_rows[0].id) for h in hits)      # parents never returned
    assert list(parents.values()) == [parent_rows[0].chunk_text]
    assert other == {}                                                                  # ACL on parents too


def test_copies_kept_per_document_and_reindex_replaces(db, monkeypatch):
    """R8: each document owns its chunks, so deleting one copy can't empty the other; retrieval returns one copy."""
    _offline(monkeypatch)
    rag = RAGService()
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    text = "Idempotency keys make retries safe by storing the first result and returning it for any repeat. " * 3

    async def run():
        async with db() as s:
            first = await rag.index_document(s, a, "knowledge", "notes-1", text)
            copy = await rag.index_document(s, a, "knowledge", "notes-2", text)        # same owner: kept too
            other_owner = await rag.index_document(s, b, "knowledge", "notes-3", text)  # another owner: kept
            again = await rag.index_document(s, a, "knowledge", "notes-1", text)       # re-index replaces
            await s.commit()
            hits = await rag.retrieve_hybrid(s, "idempotency keys retries", user_id=a, top_k=5)
            rows = (await s.execute(select(SemanticEmbedding).where(SemanticEmbedding.user_id == a))).scalars().all()
            return first, copy, other_owner, again, rows, hits
    first, copy, other_owner, again, rows, hits = asyncio.run(run())
    assert first >= 1 and copy == first and other_owner == first and again == first
    assert len([r for r in rows if r.chunk_level == "child"]) == 2 * first
    assert len(hits) == first                                   # the duplicate document's copy is collapsed
    assert {h["user_id"] for h in hits} == {a}


def test_legacy_chunker_still_available(db, monkeypatch):
    _offline(monkeypatch)
    from app.core.config import settings
    monkeypatch.setattr(settings, "RAG_CHUNKER", "legacy")
    rag = RAGService()

    async def run():
        async with db() as s:
            n = await rag.index_document(s, str(uuid.uuid4()), "knowledge", "d", LONG_SECTION)
            return n, (await s.execute(select(SemanticEmbedding))).scalars().all()
    n, rows = asyncio.run(run())
    assert n == len(RAGService.chunk_text(LONG_SECTION))
    assert all(r.chunk_level is None and r.parent_id is None for r in rows)
    assert json.loads(rows[0].metadata_json)["chunker"] == "legacy-600c"
