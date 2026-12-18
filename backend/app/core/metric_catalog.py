"""
Metric catalogue (LLD #58).

Every metric the backend emits is declared here with its kind, unit and meaning, so dashboards and
alerts have one reviewed list to build on. `MetricsRegistry` checks names against it: an undeclared
name is still recorded (production never breaks over a metric) but is counted in
`metrics.uncatalogued`, and a test fails if the code emits a name that isn't listed.

Rules: names are `area.what` in lower case; no ids, content or PII in names or labels; histograms
are milliseconds (`_ms`). Templated names (`dep.{dep}.failures`) are expanded over their allowed values.
"""
from dataclasses import dataclass
from typing import Dict, Iterable, Tuple


@dataclass(frozen=True)
class MetricDef:
    kind: str          # counter | histogram
    unit: str          # count | ms | seconds | tokens
    description: str
    alert: str = ""    # suggested alert, if any


_C, _H, _G = "counter", "histogram", "gauge"

_BASE: Dict[str, MetricDef] = {
    # ── live WebSocket transport ─────────────────────────────────────────────────────────────
    "sessions.auto_ended": MetricDef(_C, "count", "Abandoned live sessions ended by the cleanup"),
    "ws.connections_opened": MetricDef(_C, "count", "Live sockets accepted after auth"),
    "ws.connections_closed": MetricDef(_C, "count", "Live sockets closed (any reason)"),
    "ws.slow_client_disconnects": MetricDef(_C, "count", "Sockets closed 1013 because the client could not keep up",
                                            "rate > 1% of connections over 15 min"),
    "ws.envelope_invalid": MetricDef(_C, "count", "Outbound frames that failed envelope validation", "any > 0"),
    "ws.fenced_out": MetricDef(_C, "count", "Sockets closed 4409 because a newer connection took the channel"),
    "ws.fenced_write_dropped": MetricDef(_C, "count", "Writes skipped by a connection that no longer owns the session"),
    # ── ASR ──────────────────────────────────────────────────────────────────────────────────
    "asr.gaps_recorded": MetricDef(_C, "count", "Transcript discontinuities persisted after an ASR disconnect",
                                   "rate rising for 10 min"),
    "asr.session_seconds": MetricDef(_C, "seconds", "Seconds of live audio sent to the ASR provider"),
    # ── answers / LLM ────────────────────────────────────────────────────────────────────────
    "answers.completed": MetricDef(_C, "count", "REST answers completed"),
    "answers.stream_completed": MetricDef(_C, "count", "Streamed REST answers completed"),
    "answers.repeat_improved": MetricDef(_C, "count", "Repeated questions sent to the model with the earlier answer to improve on"),
    "answers.latency_ms": MetricDef(_H, "ms", "REST answer total latency"),
    "answers.stream_latency_ms": MetricDef(_H, "ms", "Streamed answer total latency"),
    "answers.claim_guard_flagged": MetricDef(_C, "count", "Answers with an unsupported first-person claim"),
    "answers.relevance_flagged": MetricDef(_C, "count", "Answers that look off-topic for the question"),
    "llm.first_token_ms": MetricDef(_H, "ms", "Time to the first streamed token (LLD target < 1.5 s P95 end to end)",
                                    "P95 > 1500 ms for 15 min"),
    "llm.failover_before_first_token": MetricDef(_C, "count", "A provider failed before its first token and the next one was tried"),
    "trace.spans_exported": MetricDef(_C, "count", "Spans sent to the OTLP endpoint (LLD #57)"),
    "trace.spans_dropped": MetricDef(_C, "count", "Spans dropped: export failed or queue full", "any > 0 for 15 min"),
    "trace.export_failed": MetricDef(_C, "count", "OTLP export requests that failed"),
    "llm.unavailable": MetricDef(_C, "count", "No provider could answer (503 / WS error)", "any > 0 for 5 min"),
    "llm.generation_ms": MetricDef(_H, "ms", "Streamed answer from request to last token (model in the llm.stream span)"),
    "llm.skipped_context_window": MetricDef(_C, "count", "Models skipped because the prompt exceeds their context window"),
    "llm.prompt_too_large": MetricDef(_C, "count", "Prompts larger than every model's context window (503)",
                                      "any > 0: a context budget is not being applied"),
    # ── predictive engine (LLD #24/#26/#27) ─────────────────────────────────────────────────
    "mock_asr.sessions": MetricDef(_C, "count", "Mock interview mic transcription sockets opened (Speechmatics)"),
    "mock_asr.seconds": MetricDef(_C, "seconds", "Mock interview mic transcription seconds (Speechmatics cost)"),
    "mock_asr.provider_failed": MetricDef(_C, "count", "Mock interview transcription provider failures",
                                         alert="any sustained increase: Speechmatics key, quota or region"),
    "prediction.provisional_started": MetricDef(_C, "count", "Provisional answers started from a predicted question"),
    "prediction.provisional_cancelled": MetricDef(_C, "count", "Provisional answers cancelled (question changed)"),
    "prediction.promoted": MetricDef(_C, "count", "Provisional answers promoted to final (exact fingerprint match)"),
    "prediction.rejected": MetricDef(_C, "count", "Provisional answers not promoted (fingerprints differed)"),
    "prediction.provisional_superseded": MetricDef(_C, "count", "Provisional answers replaced by a fresh final answer"),
    "prediction.provisional_discarded": MetricDef(_C, "count", "Provisional answers dropped unused (new prediction, cancel, session end)"),
    # ── retrieval / cache ────────────────────────────────────────────────────────────────────
    "retrieval.deadline_cancelled": MetricDef(_C, "count", "Retrieval adapters cancelled at the deadline"),
    "cache.valkey_fallback": MetricDef(_C, "count", "Valkey calls answered by the in-process fallback", "any sustained rate"),
    "cache.evidence_hit": MetricDef(_C, "count", "Versioned evidence cache hits"),
    "cache.evidence_miss": MetricDef(_C, "count", "Versioned evidence cache misses or stale versions"),
    "cache.embedding_hit": MetricDef(_C, "count", "Query embeddings served from the embedding cache"),
    "cache.embedding_miss": MetricDef(_C, "count", "Query embeddings computed by a provider (then cached)"),
    "rag.embedding_degraded": MetricDef(_C, "count", "A document fell back to the local embedder after every provider failed",
                                        "any sustained rate"),
    "rag.rerank_fallback": MetricDef(_C, "count", "Cross-encoder reranker unavailable or failed; fusion used"),
    "rag.embed_query_ms": MetricDef(_H, "ms", "Query embedding time (cache lookup + provider call)"),
    "rag.vector_search_ms": MetricDef(_H, "ms", "pgvector HNSW search (or in-process cosine fallback)"),
    "rag.fts_search_ms": MetricDef(_H, "ms", "Keyword search (Postgres FTS with GIN, or the Python matcher)"),
    "rag.fuse_ms": MetricDef(_H, "ms", "Reciprocal Rank Fusion of vector and keyword results"),
    "rag.rerank_ms": MetricDef(_H, "ms", "Reranking of hybrid candidates (fusion or cross-encoder)"),
    "rag.near_duplicate_dropped": MetricDef(_C, "count", "Retrieved chunks dropped as near-copies of a better-ranked one"),
    "jobs.parse_ms": MetricDef(_H, "ms", "Document parse time in the isolated parser process"),
    # ── process (sampled every 15 s; gauges hold the latest value) ───────────────────────────
    "process.rss_mb": MetricDef(_G, "mb", "Resident memory of this process"),
    "process.peak_rss_mb": MetricDef(_G, "mb", "Highest resident memory since start"),
    "process.private_mb": MetricDef(_G, "mb", "Private memory (what this process alone costs; Render 512 MB plan)",
                                    "> 400 for 10 min"),
    "process.threads": MetricDef(_G, "count", "OS threads (Linux) or Python threads (elsewhere)"),
    "process.startup_ms": MetricDef(_G, "ms", "Process start to ready-to-serve (interpreter + imports + lifespan)",
                                    "> 60000"),
    "jobs.parse_timeout": MetricDef(_C, "count", "Document parses killed at the timeout", "any > 0"),
    "jobs.parse_pool_restarted": MetricDef(_C, "count", "Parser process died and was restarted", "any sustained rate"),
    # ── entitlements ─────────────────────────────────────────────────────────────────────────
    "entitlement.blocks_charged": MetricDef(_C, "count", "Half-hour blocks charged"),
    "entitlement.blocks_reused": MetricDef(_C, "count", "Blocks already paid (reconnects)"),
    "entitlement.insufficient_tokens": MetricDef(_C, "count", "Sessions or blocks refused for lack of tokens"),
    # ── background jobs ──────────────────────────────────────────────────────────────────────
    "jobs.completed": MetricDef(_C, "count", "Background jobs completed"),
    "llm.hedge_started": MetricDef(_C, "count", "Live answers where the backup model was started (primary slow)"),
    "llm.hedge_won": MetricDef(_C, "count", "Hedged answers where the backup produced the first token"),
    "routing.decide_ms": MetricDef(_H, "ms", "Time the router takes to plan one call (target < 1 ms P99)"),
    "routing.probe_skipped": MetricDef(_C, "count", "Models skipped because their half-open probe was already running"),
    "routing.regenerated": MetricDef(_C, "count", "Live answers asked for again within 30 s (counted against the model)"),
    "mock.transition": MetricDef(_C, "count", "Mock-interview state machine transitions"),
    "mock.version_conflict": MetricDef(_C, "count", "Mock-interview requests rejected by the version check"),
    "jobs.public_fetch_indexed": MetricDef(_C, "count", "Allowlisted public pages fetched and indexed"),
    "jobs.public_fetch_refused": MetricDef(_C, "count", "Public fetches refused (allowlist, robots, login wall, ...)"),
    "ingest.profile_llm_used": MetricDef(_C, "count", "Documents whose type/metadata came from the LLM fallback"),
    "ingest.profile_llm_failed": MetricDef(_C, "count", "LLM profile fallback failed; rules profile kept"),
    "jobs.pii_names_unchecked": MetricDef(_C, "count", "Public pages indexed without the name check (NER unavailable)",
                                          "any > 0: install presidio/spaCy or check the CPU child process"),
    "intel.pii_names_unchecked": MetricDef(_C, "count", "Shared experiences processed without the name check (NER unavailable)",
                                           "any > 0: install presidio/spaCy or check the CPU child process"),
    "pii.ner_skipped_memory": MetricDef(_C, "count", "Name check skipped: too little free container memory (checksum rules still applied)",
                                        "sustained: the instance is near its memory limit"),
    "jobs.reembedded_chunks": MetricDef(_C, "count", "Chunks re-embedded with the current embedding model (R8)"),
    "jobs.retried": MetricDef(_C, "count", "Background jobs re-queued after a failure"),
    "jobs.dead_lettered": MetricDef(_C, "count", "Background jobs moved to the DLQ", "any > 0"),
    "jobs.ingest_from_original": MetricDef(_C, "count", "Ingestions that re-extracted text from the stored original"),
    "jobs.ingest_from_db": MetricDef(_C, "count", "Ingestions that used the Postgres text (no usable original)"),
    # ── document extraction (LLD #34) ─────────────────────────────────────────────────────────
    "documents.extracted": MetricDef(_C, "count", "Uploaded documents extracted and verified against the file"),
    "documents.re_extracted": MetricDef(_C, "count", "Uploads where verification found missed text and re-extracted it"),
    "documents.ocr_images": MetricDef(_C, "count", "Images read by OCR (scanned pages, picture resumes)"),
    "documents.figures_read": MetricDef(_C, "count", "Diagrams/charts/screenshots described or charts read from XML"),
    "documents.incomplete": MetricDef(_C, "count", "Uploads with text that could not be read (reported to the user)"),
    # ── storage ──────────────────────────────────────────────────────────────────────────────
    "storage.object_put": MetricDef(_C, "count", "Files written to object storage"),
    "storage.object_put_failed": MetricDef(_C, "count", "Object-storage writes that failed (upload kept in the DB)"),
    "storage.object_get_failed": MetricDef(_C, "count", "Object-storage reads that failed (ingestion used DB text)"),
    "storage.checksum_mismatch": MetricDef(_C, "count", "Stored originals whose bytes did not match their recorded checksum", "any > 0"),
    # ── interview intelligence (LLD #32/#33) ─────────────────────────────────────────────────
    "intel.experiences_processed": MetricDef(_C, "count", "Consented experiences turned into question patterns"),
    "intel.experiences_skipped_no_consent": MetricDef(_C, "count", "Experiences skipped because consent was missing or withdrawn"),
    # ── meta ─────────────────────────────────────────────────────────────────────────────────
    "metrics.uncatalogued": MetricDef(_C, "count", "Emitted metric names missing from this catalogue", "any > 0"),
}

_TEMPLATES: Tuple[Tuple[str, Iterable[str], MetricDef], ...] = (
    ("dep.{x}.failures", ("postgres", "valkey", "asr", "llm"), MetricDef(_C, "count", "Failed calls to a dependency")),
    ("dep.{x}.degraded", ("postgres", "valkey", "asr", "llm"), MetricDef(_C, "count", "Dependency went from ok to degraded", "any > 0")),
    ("security.{x}", ("auth_denied", "rate_limited", "oauth_rejected", "socket_flood", "socket_rejected", "jobs_failed",
                      "accounts_deleted"),
     MetricDef(_C, "count", "Refused requests by kind; bursts alert (core/alerts.py)", "sudden rise")),
    ("dep.{x}.recovered", ("postgres", "valkey", "asr", "llm"), MetricDef(_C, "count", "Dependency recovered")),
    ("persist.{x}.buffered", ("segment",), MetricDef(_C, "count", "Failed writes kept for retry")),
    ("persist.{x}.recovered", ("segment",), MetricDef(_C, "count", "Buffered writes saved on retry")),
    ("persist.{x}.dropped", ("segment",), MetricDef(_C, "count", "Buffered writes dropped because the buffer was full", "any > 0")),
    ("persist.{x}.discarded", ("segment",), MetricDef(_C, "count", "Buffered writes discarded as permanently invalid")),
)

CATALOG: Dict[str, MetricDef] = dict(_BASE)
for _tpl, _values, _def in _TEMPLATES:
    for _v in _values:
        CATALOG[_tpl.replace("{x}", _v)] = _def

TEMPLATE_PREFIXES = tuple(t.split("{x}")[0] for t, _, _ in _TEMPLATES)


def is_catalogued(name: str) -> bool:
    return name in CATALOG
