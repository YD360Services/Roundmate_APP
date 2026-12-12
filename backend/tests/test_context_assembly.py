"""R5 context assembly: dedupe across sources, priority, cut-off, parent expansion, budget, manifest without text."""
import json

from app.services.context_assembly import assemble, drop_covered_snippets


def hit(i, text, score, **kw):
    base = {"id": f"c{i}", "text": text, "rerank_score": score, "source_type": "knowledge", "source_id": "d1",
            "user_id": "u1"}
    base.update(kw)
    return base


def test_drops_chunk_already_in_resume():
    resume = "Built a payments ledger in Go that handled ten thousand writes per second."
    hits = [hit(1, resume, 1.0), hit(2, "Led the migration from MySQL to Postgres with zero downtime.", 0.9)]
    out = assemble(hits, already_in_prompt=[resume], min_priority=0.0)
    assert [s["id"] for s in out.sources] == ["c2"]
    assert out.dropped["duplicate"] == 1


def test_drops_near_duplicate_chunks_from_different_documents():
    a = "Kafka consumers lag when the handler is slower than the producer. We added partitions to fix it."
    hits = [hit(1, a, 1.0), hit(2, a.upper(), 0.95, source_id="d2")]
    out = assemble(hits, min_priority=0.0)
    assert len(out.sources) == 1 and out.dropped["duplicate"] == 1


def test_own_documents_outrank_shared_pool_at_equal_relevance():
    hits = [hit(1, "Shared note about retries and backoff with jitter for flaky calls.", 1.0, user_id=None),
            hit(2, "My resume line about retries with exponential backoff in the billing service.", 1.0,
                source_type="resume")]
    out = assemble(hits, min_priority=0.0)
    assert out.sources[0]["id"] == "c2" and out.sources[1]["shared"] is True
    assert "Shared Knowledge" in out.text


def test_company_focus_boost():
    hits = [hit(1, "General notes on designing a cache layer for read heavy traffic.", 1.0),
            hit(2, "Notes for the Stripe loop: idempotency keys on every payment request.", 0.95)]
    out = assemble(hits, company="Stripe", role="Senior Backend Engineer", min_priority=0.0)
    assert out.sources[0]["id"] == "c2"


def test_relative_cutoff_drops_weak_hits():
    hits = [hit(1, "Strong answer about the sharding strategy we used for user data.", 1.0),
            hit(2, "Barely related sentence about office snacks and team lunches.", 0.3)]
    out = assemble(hits, min_priority=0.6)
    assert [s["id"] for s in out.sources] == ["c1"] and out.dropped["weak"] == 1


def test_parent_expansion_once_per_section():
    parent = ("We ran canary deploys for every service change. "
              "Rollbacks were automatic when error rates rose above two percent.")
    hits = [hit(1, "[Deploys] We ran canary deploys for every service change.", 1.0, parent_id="p1",
                section_path="Deploys"),
            hit(2, "[Deploys] Rollbacks were automatic when error rates rose above two percent.", 0.9,
                parent_id="p1", section_path="Deploys")]
    out = assemble(hits, parents={"p1": parent}, min_priority=0.0)
    assert len(out.sources) == 1 and out.sources[0]["expanded"] is True
    assert "Rollbacks were automatic" in out.text


def test_budget_respected():
    def body(i):
        return " ".join(f"Document {i} sentence {j} describes a different part of system number {i * 100 + j}."
                        for j in range(12))
    hits = [hit(i, body(i), 1.0 - i * 0.01) for i in range(5)]
    out = assemble(hits, budget_tokens=300, min_priority=0.0)
    assert out.tokens <= 300 and out.dropped["budget"] >= 1


def test_manifest_has_no_text():
    secret = "Private detail about my salary negotiation at Acme Corp in great depth here."
    out = assemble([hit(1, secret, 1.0, section_path="Notes")], min_priority=0.0)
    dumped = json.dumps(out.manifest())
    assert "salary" not in dumped and out.manifest()["sources"][0]["id"] == "c1"


def test_drop_covered_snippets():
    kc = "Reference Document [notes]: We added partitions to fix the consumer lag problem.\nOther line stays."
    assembled = "- [Knowledge] We added partitions to fix the consumer lag problem."
    assert drop_covered_snippets(kc, assembled) == "Other line stays."


def test_empty_input():
    out = assemble([])
    assert out.text == "" and out.sources == []
