"""Company directory: normalization, search keys, ranking, the public search endpoint and the CSV importer.

Uses an isolated in-memory SQLite (like test_model_catalog.py); no network."""
import asyncio
import gzip

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import companies as api
from app.db.database import Base, get_db
from app.db.models import Company, CompanySearchKey
from app.services import company_directory as cd
from app.services.company_directory import CompanyRecord, build_keys, normalize, search_companies, upsert_companies

SEED = [
    CompanyRecord("test", "1", "Google", "google.com", None, 900, ["Alphabet Google"]),
    CompanyRecord("test", "2", "Goodreads", "https://www.goodreads.com/", None, 200),
    CompanyRecord("test", "3", "Tata Consultancy Services", "tcs.com", "https://logo.example/tcs.png", 700, ["TCS"]),
    CompanyRecord("test", "4", "Larsen & Toubro", "larsentoubro.com", None, 600, ["L&T"]),
    CompanyRecord("test", "5", "CRED", "cred.club", None, 300),
    CompanyRecord("test", "6", "Credit Karma", "creditkarma.com", None, 400),
    CompanyRecord("test", "7", "J.P. Morgan", "jpmorgan.com", None, 800),
    CompanyRecord("test", "8", "HCLTech", "hcltech.com", None, 650, ["HCL Technologies"]),
    CompanyRecord("test", "9", "Zepto", "zeptonow.com", None, 150),
    CompanyRecord("test", "10", "Nestlé", "nestle.com", None, 500),
    CompanyRecord("test", "11", "Tiny Startup Labs", None, None, 0),
]


def test_normalize():
    assert normalize("L&T") == "lt"
    assert normalize("  J.P.   Morgan ") == "jp morgan"
    assert normalize("Nestlé") == "nestle"
    assert normalize("%_'") == ""


def test_build_keys_cover_name_alias_words_and_domain():
    keys = dict(build_keys("Tata Consultancy Services Ltd", ["TCS"], "tcs.com"))
    assert keys["tata consultancy services ltd"] == "name"
    assert keys["tataconsultancyservicesltd"] == "name"
    assert keys["tcs"] == "alias"
    assert keys["consultancy services ltd"] == "word"
    assert "ltd" not in keys            # generic later word
    assert dict(build_keys("Zepto", [], "zeptonow.com"))["zeptonow"] == "alias"


def _db():
    async def make():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as s:
            await upsert_companies(s, SEED)
        return engine, Session
    return make


def _names(rows):
    return [r["name"] for r in rows]


def test_search_ranking_and_matching():
    async def go():
        cd._cache.clear()
        engine, Session = await _db()()
        async with Session() as s:
            assert _names(await search_companies(s, "goo"))[:2] == ["Google", "Goodreads"]
            assert _names(await search_companies(s, "cred")) == ["CRED", "Credit Karma"]   # exact first
            assert _names(await search_companies(s, "l&t"))[0] == "Larsen & Toubro"
            assert _names(await search_companies(s, "tcs"))[0] == "Tata Consultancy Services"
            assert _names(await search_companies(s, "consultancy")) == ["Tata Consultancy Services"]
            assert _names(await search_companies(s, "jpmorgan")) == ["J.P. Morgan"]
            assert _names(await search_companies(s, "jp morg")) == ["J.P. Morgan"]
            assert _names(await search_companies(s, "hcl tech"))[0] == "HCLTech"
            assert _names(await search_companies(s, "nestle")) == ["Nestlé"]
            assert _names(await search_companies(s, "zeptonow")) == ["Zepto"]
            assert _names(await search_companies(s, "tiny")) == ["Tiny Startup Labs"]
            assert await search_companies(s, "zzzz-nothing") == []
            assert await search_companies(s, "%") == (await search_companies(s, ""))   # no wildcard injection
            top = await search_companies(s, "", limit=3)
            assert _names(top) == ["Google", "J.P. Morgan", "Tata Consultancy Services"]
            tcs = (await search_companies(s, "tata"))[0]
            assert tcs == {"name": "Tata Consultancy Services", "domain": "tcs.com", "logo": "https://logo.example/tcs.png"}
            assert (await search_companies(s, "goodreads"))[0]["domain"] == "goodreads.com"
        await engine.dispose()
    asyncio.run(go())


def test_upsert_updates_and_rebuilds_keys():
    async def go():
        cd._cache.clear()
        engine, Session = await _db()()
        async with Session() as s:
            await upsert_companies(s, [CompanyRecord("test", "8", "HCL Tech", "hcltech.com", None, 650)])
            assert (await s.execute(select(func.count()).select_from(Company))).scalar() == len(SEED)
            assert _names(await search_companies(s, "hcl technologies")) == []   # old alias gone
            assert _names(await search_companies(s, "hcl tech")) == ["HCL Tech"]
            keys = (await s.execute(select(func.count()).select_from(CompanySearchKey))).scalar()
            assert keys > len(SEED)
        await engine.dispose()
    asyncio.run(go())


def test_search_endpoint():
    async def go():
        cd._cache.clear()
        engine, Session = await _db()()

        async def override_db():
            async with Session() as s:
                yield s
        app = FastAPI()
        app.include_router(api.router, prefix="/api/v1")
        app.dependency_overrides[get_db] = override_db
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            r = await c.get("/api/v1/companies/search", params={"q": "Cred", "limit": 1})
            assert r.status_code == 200
            assert r.json() == {"companies": [{"name": "CRED", "domain": "cred.club", "logo": None}]}
            assert (await c.get("/api/v1/companies/search", params={"limit": 50})).status_code == 422
            assert (await c.get("/api/v1/companies/search", params={"q": "x" * 101})).status_code == 422
        await engine.dispose()
    asyncio.run(go())


def test_csv_importer(tmp_path, monkeypatch):
    from scripts import import_companies as imp
    path = tmp_path / "companies.csv.gz"
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        fh.write("source,source_id,name,domain,logo_url,popularity,aliases\n"
                 "wikidata,Q95,Google,google.com,,900,Alphabet Google\n"
                 "wikidata,Q1,,nameless.com,,1,\n"
                 "wikidata,Q2,Razorpay,razorpay.com,,12.0,Razorpay Software|RZP\n")
    recs = list(imp.read_records(str(path)))
    assert [r.name for r in recs] == ["Google", "Razorpay"]
    assert recs[1].aliases == ["Razorpay Software", "RZP"] and recs[1].popularity == 12

    async def go():
        cd._cache.clear()
        engine, Session = await _db()()
        monkeypatch.setattr(imp.database, "SessionLocal", Session)
        assert await imp.run(str(path)) == 2
        async with Session() as s:
            assert _names(await search_companies(s, "rzp")) == ["Razorpay"]
        await engine.dispose()
    asyncio.run(go())


def test_legal_suffix_gives_exact_match_and_branches_dedupe():
    async def go():
        cd._cache.clear()
        engine, Session = await _db()()
        async with Session() as s:
            await upsert_companies(s, [
                CompanyRecord("test", "20", "Netflix Animation Studios", "netflixanimation.com", None, 950),
                CompanyRecord("test", "21", "Netflix, Inc.", "netflix.com", None, 500),
                CompanyRecord("test", "22", "Cognizant Technology Solutions", "cognizant.com", None, 600),
                CompanyRecord("test", "23", "Cognizant (India)", "cognizant.com", None, 100),
            ])
            assert _names(await search_companies(s, "netflix"))[0] == "Netflix, Inc."
            assert _names(await search_companies(s, "cognizant")) == ["Cognizant Technology Solutions"]
        await engine.dispose()
    asyncio.run(go())


def test_wikidata_tsv_parsing():
    from scripts import fetch_wikidata_companies as wd
    lines = iter([
        "?item\t?name_en\t?name_mul\t?sites\t?logo_file\t?sitelinks\t?aliases",
        '<http://www.wikidata.org/entity/Q312>\t"Apple Inc."@en\t\t"https://apple.com/ https://www.apple.com.cn/"\t'
        '<http://commons.wikimedia.org/wiki/Special:FilePath/Apple%20logo%20black.svg>\t"184"^^<http://www.w3.org/2001/XMLSchema#int>\t"Apple|Apple Computer"@en',
        '<http://www.wikidata.org/entity/Q9>\t\t"Zepto"\t\t\t3\t',
        '<http://www.wikidata.org/entity/Q10>\t\t\t"https://x.example"\t\t3\t',   # no name: skipped
    ])
    rows = list(wd.rows_from_tsv(lines))
    assert [r["source_id"] for r in rows] == ["Q312", "Q9"]
    apple = rows[0]
    assert apple["name"] == "Apple Inc." and apple["domain"] == "apple.com"
    assert apple["logo_url"] == "https://commons.wikimedia.org/wiki/Special:FilePath/Apple%20logo%20black.svg?width=64"
    assert apple["aliases"] == "Apple|Apple Computer"
    assert int(apple["popularity"]) == wd.POPULARITY_BASE + 1840 + 5
    assert rows[1]["name"] == "Zepto" and rows[1]["domain"] == ""


def test_pdl_conversion(tmp_path):
    from scripts import convert_pdl_companies as pdl
    src = tmp_path / "pdl.csv"
    src.write_text(
        "id,name,website,size,linkedin_url,industry\n"
        "a1,browserstack,browserstack.com,1001-5000,linkedin.com/company/browserstack,software\n"
        "a2,tiny shop,tinyshop.com,1-10,,retail\n"
        "a3,google,google.com,10001+,,internet\n"
        "a4,no site co,,51-200,,\n"
        "a5,BrowserStack Dup,https://www.browserstack.com/,51-200,,\n", encoding="utf-8")
    out = tmp_path / "out.csv.gz"
    stats = pdl.convert(str(src), str(out), {"google.com"}, "11-50")
    assert stats == {"written": 1, "no_website": 1, "too_small": 1, "in_wikidata": 1, "duplicate": 1}
    with gzip.open(out, "rt", encoding="utf-8") as fh:
        rows = list(__import__("csv").DictReader(fh))
    assert rows == [{"source": "pdl", "source_id": "a1", "name": "Browserstack", "domain": "browserstack.com",
                     "logo_url": "", "popularity": "61", "aliases": ""}]
    jl = tmp_path / "pdl.json"
    jl.write_text('{"id": "b1", "name": "acme labs", "website": "acme.io", "size": "51-200"}\n', encoding="utf-8")
    assert pdl.convert(str(jl), str(out), set(), "11-50")["written"] == 1
    assert pdl.display_name("people data labs") == "People Data Labs"
    assert pdl.display_name("HCLTech") == "HCLTech"


def test_user_typed_company_is_added_once_and_ranks_below_imported():
    async def go():
        cd._cache.clear()
        engine, Session = await _db()()
        async with Session() as s:
            assert await cd.record_user_company(s, "  Acme   Robotics ") is True
            assert await cd.record_user_company(s, "acme robotics") is False          # same name: not added twice
            assert await cd.record_user_company(s, "Google") is False                 # already known (name)
            assert await cd.record_user_company(s, "TCS") is False                    # already known (alias)
            assert await cd.record_user_company(s, "googl") is True                   # a new name, even if close
            rows = (await s.execute(select(Company).where(Company.source == "user"))).scalars().all()
            assert sorted(r.name for r in rows) == ["Acme Robotics", "googl"]
            acme = next(r for r in rows if r.name == "Acme Robotics")
            assert acme.popularity == 2
            for _ in range(20):
                await cd.record_user_company(s, "ACME Robotics")
            await s.refresh(acme)
            assert acme.popularity == cd.USER_MAX_POPULARITY
            assert _names(await search_companies(s, "acme")) == ["Acme Robotics"]
            assert _names(await search_companies(s, "goo"))[:3] == ["Google", "Goodreads", "googl"]
        await engine.dispose()
    asyncio.run(go())


def test_user_typed_values_that_are_not_companies_are_not_stored():
    for bad in [None, "", " ", "x", "Target Company", "N/A", "test",
                "me@example.com", "https://evil.example", "call 9876543210"]:
        assert cd.user_company_name(bad) is None, bad
    assert cd.user_company_name(" Zeta   Labs ") == "Zeta Labs"
    assert cd.user_company_name("A" * 300) == "A" * 100


def test_live_and_mock_starts_record_the_company(monkeypatch):
    import inspect
    from app.api import mock_interviews, sessions as sess_api

    # Live session create/edit and both mock-interview starts hand the typed company to the directory.
    for fn in (sess_api.start_session, sess_api.update_session,
               mock_interviews.mock_session_start, mock_interviews.mock_interview_first_question):
        assert "remember_user_company(" in inspect.getsource(fn), fn.__name__

    async def go():
        cd._cache.clear()
        engine, Session = await _db()()
        import app.db.database as database
        monkeypatch.setattr(database, "SessionLocal", Session)
        await cd.remember_user_company("Brand New Startup")
        await cd.remember_user_company("Larsen & Toubro")
        await cd.remember_user_company("Target Company")
        await cd.remember_user_company(None)
        async with Session() as s:
            users = (await s.execute(select(Company.name).where(Company.source == "user"))).scalars().all()
            assert users == ["Brand New Startup"]
        await engine.dispose()

        # A directory failure never fails the request.
        def broken():
            raise RuntimeError("db down")
        monkeypatch.setattr(database, "SessionLocal", broken)
        await cd.remember_user_company("Another Co")
    asyncio.run(go())


def test_canonical_name_resolves_ambiguous_abbreviations():
    """Real Wikidata cases: a shared alias goes to the company it fits, unless a much better-known one has it."""
    async def go():
        engine, Session = await _db()()
        async with Session() as s:
            await upsert_companies(s, [
                CompanyRecord("wikidata", "Q10", "Lithuanian National Radio and Television", "lrt.lt", None, 100310, ["L&T"]),
                CompanyRecord("wikidata", "Q11", "Larsen & Toubro", "larsentoubro.com", None, 100200, ["L&T"]),
                CompanyRecord("wikidata", "Q12", "PricewaterhouseCoopers", "pwc.com", None, 100540, ["PwC"]),
                CompanyRecord("wikidata", "Q13", "Pratt & Whitney Canada", "pwc.ca", None, 100210, ["PwC"]),
                CompanyRecord("wikidata", "Q14", "Widener Library", "hcl.harvard.edu", None, 100110, ["HCL"]),
                CompanyRecord("wikidata", "Q15", "HCL Enterprise", "hcl.com", None, 100050, ["HCL"]),
            ])
            assert await cd.canonical_company_name(s, "L&T") == "Larsen & Toubro"
            assert await cd.canonical_company_name(s, "PwC") == "PricewaterhouseCoopers"
            assert await cd.canonical_company_name(s, "HCL") == "HCL Enterprise"
            assert await cd.canonical_company_name(s, "Tata Consultancy Services Ltd") == "Tata Consultancy Services"
            assert await cd.canonical_company_name(s, "Unknown Co") is None
        await engine.dispose()
    asyncio.run(go())


def test_canonical_name_fixes_ge_and_p_and_g():
    async def go():
        engine, Session = await _db()()
        async with Session() as s:
            await upsert_companies(s, [
                CompanyRecord("wikidata", "Q22673", "Project Gutenberg", "gutenberg.org", None, 100815, ["PG"]),
                CompanyRecord("wikidata", "Q212405", "Procter & Gamble", "pg.com", None, 100635, ["P&G", "PG"]),
                CompanyRecord("wikidata", "Q54173", "General Electric", "ge.com", None, 100715,
                              ["GE", "General Electric Company"]),
                CompanyRecord("wikidata", "Q999", "Gepard Express", "gepard.example", None, 100040, ["GE"]),
                CompanyRecord("wikidata", "Q100", "Mahindra & Mahindra", "mahindra.com", None, 100250, ["M&M"]),
                CompanyRecord("wikidata", "Q101", "Moto Morini", "motomorini.example", None, 100150, ["M&M"]),
            ])
            for typed in ("P&G", "p & g", "Procter and Gamble"):
                assert await cd.canonical_company_name(s, typed) == "Procter & Gamble", typed
            assert await cd.canonical_company_name(s, "PG") == "Project Gutenberg"     # no '&': the bigger "PG"
            assert await cd.canonical_company_name(s, "GE") == "General Electric"
            assert await cd.canonical_company_name(s, "General Electric Co.") == "General Electric"
            assert await cd.canonical_company_name(s, "M&M") == "Mahindra & Mahindra"
        await engine.dispose()
    asyncio.run(go())


def test_wikidata_query_keeps_recently_dissolved_well_known_companies():
    from scripts import fetch_wikidata_companies as wd
    assert "YEAR(?dissolved) >= 2020 && ?links >= 20" in wd.QUERY
    assert "FILTER NOT EXISTS { ?item wdt:P576 ?dissolved }" not in wd.QUERY


def test_ampersand_names_get_their_short_form():
    keys = dict(cd.build_keys("Mahindra & Mahindra Ltd"))
    assert keys.get("mm") == "alias"
    assert "lnrt" not in dict(cd.build_keys("Lithuanian National Radio and Television"))   # 5+ letters: not typed
    assert "pg" not in dict(cd.build_keys("Project Gutenberg"))


def test_ampersand_query_prefers_the_ampersand_company():
    async def go():
        engine, Session = await _db()()
        async with Session() as s:
            await upsert_companies(s, [
                CompanyRecord("wikidata", "Q22673", "Project Gutenberg", "gutenberg.org", None, 100815, ["PG"]),
                CompanyRecord("wikidata", "Q212405", "Procter & Gamble", "pg.com", None, 100635, ["PG"]),
                CompanyRecord("wikidata", "Q101", "Moto Morini", "motomorini.example", None, 100150, ["M&M"]),
                CompanyRecord("wikidata", "Q100", "Mahindra & Mahindra", "mahindra.com", None, 100415, []),
            ])
            assert (await search_companies(s, "p&g"))[0]["name"] == "Procter & Gamble"
            assert (await search_companies(s, "pg"))[0]["name"] == "Project Gutenberg"
            assert (await search_companies(s, "m&m"))[0]["name"] == "Mahindra & Mahindra"
            assert await cd.canonical_company_name(s, "M&M") == "Mahindra & Mahindra"   # no "M&M" alias needed
        await engine.dispose()
    asyncio.run(go())
