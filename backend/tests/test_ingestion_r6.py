"""R6 ingestion breadth: payload schemas, document profiling, PII recognizers, allowlisted public fetcher."""
import asyncio

import httpx
import pytest

from app.core.config import settings
from app.schemas.ingestion import DocumentIngestionJob, PublicSourceFetchJob
from app.services import public_fetcher as pf
from app.services.document_profile import classify, detect_language, profile
from app.core.pii import luhn_ok, redact, verhoeff_ok


# ---- schemas
def test_ingestion_job_rejects_unknown_type_and_ownerless_private_docs():
    with pytest.raises(Exception):
        DocumentIngestionJob.model_validate({"source_type": "evil", "source_id": "x"})
    assert DocumentIngestionJob(source_type="resume", source_id="x").owner_problem() == "owner_required"
    assert DocumentIngestionJob(user_id="u", source_type="knowledge", source_id="x", content="t").owner_problem() \
        == "private_text_in_payload"
    assert DocumentIngestionJob(source_type="interview_bank", content="seed").owner_problem() is None


def test_fetch_job_requires_https():
    with pytest.raises(Exception):
        PublicSourceFetchJob(url="http://example.com/a")
    assert PublicSourceFetchJob(url="https://example.com/a").url


# ---- PII
def test_checksums():
    assert luhn_ok("4111 1111 1111 1111") and not luhn_ok("1234 5678 1234 5678")
    assert verhoeff_ok("234123412346") and not verhoeff_ok("234123412345")


def test_redact_kinds_and_false_positives():
    text = ("Mail a@b.com, card 4111 1111 1111 1111, order 1234567812345678, aadhaar 2341 2341 2346, "
            "call +91 98765 43210, ssn 123-45-6789, PAN ABCPE1234F, ts 1702345678901, date 2024-05-06")
    clean, counts = redact(text)
    for kind in ("EMAIL", "CARD", "AADHAAR", "PHONE", "SSN", "PAN"):
        assert counts.get(kind) == 1, kind
    assert "1234567812345678" in clean          # fails Luhn: an order id, not a card
    assert "1702345678901" in clean and "2024-05-06" in clean


def test_shared_intelligence_still_masks_digit_runs():
    from app.services.interview_intelligence import InterviewPatternAggregator
    out = InterviewPatternAggregator.anonymize_text("ref 1234567812345678 mail x@y.io")
    assert "[REDACTED_NUMBER]" in out and "[REDACTED_EMAIL]" in out


def test_log_filter_masks_card_but_not_timestamps():
    from app.core.logging import RedactingLogFilter
    out = RedactingLogFilter.redact_text("charged 4111111111111111 at 1702345678901")
    assert "4111111111111111" not in out and "1702345678901" in out


# ---- profiling
def test_classifier():
    resume = ("Jane Doe\nSUMMARY\nBackend engineer.\nEXPERIENCE\nSenior Software Engineer at Razorpay 2021 - Present\n"
              "Built a ledger in Go.\nEDUCATION\nB.Tech Computer Science 2014 - 2018")
    jd = ("About the role\nWe are looking for a Backend Engineer to join Stripe.\nResponsibilities\nYou will build "
          "APIs.\nRequirements\n3+ years of experience with Python and AWS.")
    ie = ("I interviewed at Amazon for SDE 2. The first round was a phone screen; the interviewer asked about LRU "
          "caches. I was asked to design a rate limiter in the onsite round.")
    qb = "Q1: What is a race condition?\nA: Two threads...\nQ2: Explain CAP.\nA: ..."
    assert classify(resume)[0] == "resume"
    assert classify(jd)[0] == "job_description"
    assert classify(ie)[0] == "interview_experience"
    assert classify(qb)[0] == "question_bank"
    assert classify("Buy milk and eggs.")[0] == "notes"
    p = profile(resume)
    assert p.companies == ["Razorpay"] and "Senior Software Engineer" in p.roles and "go" in p.skills
    assert profile(jd).companies == ["Stripe"] and profile(ie).companies == ["Amazon"]


def test_language():
    assert detect_language("The team worked on the payments system and it was one of the hardest projects for us.")[0] == "en"
    assert detect_language("El equipo de ingeniería trabaja con los sistemas de pagos y la infraestructura para "
                           "que los clientes puedan pagar con una tarjeta en el sitio.")[0] == "es"
    assert detect_language("मैंने भुगतान प्रणाली पर काम किया और यह सबसे कठिन परियोजनाओं में से एक थी")[0] == "hi"
    assert detect_language("ok")[0] == "und"


def test_profile_boosts_company_in_context_assembly():
    from app.services.context_assembly import assemble
    hits = [{"id": "a", "text": "General notes on cache design for read heavy traffic.", "rerank_score": 1.0},
            {"id": "b", "text": "Notes on idempotent payment retries and ledgers.", "rerank_score": 0.95,
             "metadata": {"profile": {"companies": ["Stripe"]}}}]
    out = assemble(hits, company="Stripe", min_priority=0.0)
    assert out.sources[0]["id"] == "b"


# ---- public fetcher
PAGE = ("<html><head><title>System design notes</title><script>evil()</script></head><body>"
        "<nav>Home | About</nav><header>Site header</header><main><h2>Rate limiting</h2>"
        "<p>A token bucket refills at a fixed rate and lets short bursts through. " + "More detail here. " * 20 +
        "</p><ul><li>Use Redis for shared counters</li></ul><div hidden>secret hidden text</div>"
        "<p>Contact the author at writer@example.com.</p></main><footer>Copyright</footer></body></html>")


def _client(routes):
    def handler(req: httpx.Request) -> httpx.Response:
        key = (req.url.host, req.url.path)
        if key not in routes:
            return httpx.Response(404)
        status, headers, body = routes[key]
        return httpx.Response(status, headers=headers, content=body.encode("utf-8"))
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


@pytest.fixture(autouse=True)
def _fetch_settings(monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_SOURCE_ALLOWLIST", "docs.example.com", raising=False)
    monkeypatch.setattr(settings, "PUBLIC_FETCH_MIN_INTERVAL_S", 0.0, raising=False)
    pf._robots_cache.clear()
    pf._rate._last.clear()


def _fetch(url, routes):
    async def go():
        async with _client(routes) as c:
            return await pf.fetch(url, client=c, resolve_check=False)
    return asyncio.run(go())


HTML = {"content-type": "text/html; charset=utf-8"}


def test_clean_page_keeps_content_and_headings():
    page = _fetch("https://docs.example.com/rl", {("docs.example.com", "/rl"): (200, HTML, PAGE)})
    assert page.title == "System design notes"
    assert "## Rate limiting" in page.text and "- Use Redis for shared counters" in page.text
    for junk in ("evil()", "Home | About", "Site header", "Copyright", "secret hidden text"):
        assert junk not in page.text


def test_refusals():
    routes = {("docs.example.com", "/robots.txt"): (200, {}, "User-agent: *\nDisallow: /private/"),
              ("docs.example.com", "/private/x"): (200, HTML, PAGE),
              ("docs.example.com", "/wall"): (200, HTML, "<p>Sign in to continue</p><div class=g-recaptcha></div>"),
              ("docs.example.com", "/pdf"): (200, {"content-type": "application/pdf"}, "%PDF"),
              ("docs.example.com", "/out"): (302, {"location": "https://evil.example.net/x"}, ""),
              ("docs.example.com", "/paid"): (402, HTML, "")}
    cases = {"https://docs.example.com/private/x": "robots_disallow",
             "https://docs.example.com/wall": "login_or_paywall",
             "https://docs.example.com/pdf": "unsupported_content_type",
             "https://docs.example.com/out": "host_not_allowlisted",
             "https://docs.example.com/paid": "access_restricted",
             "https://other.example.org/a": "host_not_allowlisted",
             "http://docs.example.com/a": "not_https",
             "https://user:pw@docs.example.com/a": "credentials_in_url",
             "https://docs.example.com:8443/a": "port_not_allowed"}
    for url, reason in cases.items():
        with pytest.raises(pf.FetchRefused) as exc:
            _fetch(url, routes)
        assert exc.value.reason == reason, url


def test_robots_error_means_no_fetch_and_empty_allowlist_disables(monkeypatch):
    with pytest.raises(pf.FetchRefused) as exc:
        _fetch("https://docs.example.com/a", {("docs.example.com", "/robots.txt"): (503, {}, "")})
    assert exc.value.reason == "robots_unavailable"
    monkeypatch.setattr(settings, "PUBLIC_SOURCE_ALLOWLIST", "", raising=False)
    with pytest.raises(pf.FetchRefused) as exc:
        _fetch("https://docs.example.com/a", {})
    assert exc.value.reason == "allowlist_empty"


def test_redirect_within_allowlist_and_subdomain():
    routes = {("docs.example.com", "/old"): (301, {"location": "/new"}, ""),
              ("docs.example.com", "/new"): (200, HTML, PAGE)}
    page = _fetch("https://docs.example.com/old", routes)
    assert page.final_url == "https://docs.example.com/new"
    assert pf.host_allowed("api.docs.example.com", ["docs.example.com"])
    assert not pf.host_allowed("docs.example.com.evil.net", ["docs.example.com"])


def test_private_addresses_blocked():
    assert asyncio.run(pf._resolves_public("localhost")) is False


def test_public_fetch_job_indexes_redacted_page(monkeypatch):
    """Job end to end with an in-memory DB: PII is redacted before indexing and chunks are public (user_id NULL)."""
    import json
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.core import job_queue as jq
    from app.db import database
    from app.db.models import Base, SemanticEmbedding, SourceProvenance

    async def fake_fetch(url, **_):
        from datetime import datetime, timezone
        from app.schemas.ingestion import PublicPage
        title, text = pf.clean_html(PAGE)
        return PublicPage(url=url, final_url=url, title=title, text=text, fetched_at=datetime.now(timezone.utc))

    async def go():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        monkeypatch.setattr(database, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
        monkeypatch.setattr(pf, "fetch", fake_fetch)
        res = await jq.execute_public_source_fetch({"url": "https://docs.example.com/rl"})
        again = await jq.execute_public_source_fetch({"url": "https://docs.example.com/rl"})
        async with database.SessionLocal() as db:
            rows = (await db.execute(select(SemanticEmbedding))).scalars().all()
            prov = (await db.execute(select(SourceProvenance))).scalars().all()
        await engine.dispose()
        return res, again, rows, prov
    res, again, rows, prov = asyncio.run(go())
    assert res["status"] == "indexed" and res["pii_redacted"] == {"EMAIL": 1}
    assert again["status"] == "indexed" and len(prov) == 1        # re-fetch replaces, never duplicates
    assert rows and all(r.user_id is None and r.source_type == "public_web" for r in rows)
    assert not any("writer@example.com" in r.chunk_text for r in rows)
    meta = json.loads(next(r.metadata_json for r in rows if r.embedding_model))
    assert meta["url"] == "https://docs.example.com/rl" and meta["profile"]["pii_redacted"] == {"EMAIL": 1}


def test_bad_payload_rejected_without_retry():
    from app.core import job_queue as jq
    assert asyncio.run(jq.execute_public_source_fetch({"url": "ftp://x"}))["reason"] == "invalid_payload"
