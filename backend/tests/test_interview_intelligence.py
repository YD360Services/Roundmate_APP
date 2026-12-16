"""LLD #32/#33: consent is durable, contributions are anonymized and only shared under consent,
patterns are k-anonymous, and withdrawal removes a contributor's effect."""
import asyncio
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db.database as db_mod
from app.db.database import Base
from app.db.models import CandidateProfile, IntelligenceConsent, InterviewExperience, InterviewQuestionPattern
from app.services import interview_intelligence as intel


@pytest.fixture
def db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def create():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(create())
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "SessionLocal", Session)

    queued = []

    async def fake_enqueue(job_type, payload, **kw):
        queued.append((job_type, payload))
        return f"job-{len(queued)}"
    from app.core.job_queue import job_queue
    monkeypatch.setattr(job_queue, "enqueue", fake_enqueue)
    yield Session, queued
    asyncio.run(engine.dispose())


def _run(Session, fn):
    async def go():
        async with Session() as s:
            return await fn(s)
    return asyncio.run(go())


def _contribute(Session, queued, uid, questions, company="Acme", role="Backend Engineer", stage="onsite"):
    async def go(s):
        await intel.set_consent(s, uid, True, False)
        return await intel.submit_experiences(s, uid, questions, company, role, stage)
    ids = _run(Session, go)
    for job_type, payload in list(queued):
        assert job_type == "interview_experience_process"
        asyncio.run(intel.process_experience(payload["experience_id"]))
    queued.clear()
    return ids


def test_consent_is_durable_and_survives_a_profile_refresh(db):
    Session, _ = db
    uid = str(uuid.uuid4())

    async def go(s):
        await intel.set_consent(s, uid, True, False)
        # the profile refresh writes verification_status; it must not touch consent any more
        s.add(CandidateProfile(user_id=uid, verification_status="imported"))
        await s.commit()
        return await intel.get_consent(s, uid), await s.get(IntelligenceConsent, uid)
    state, row = _run(Session, go)
    assert state["opt_in_consent"] is True and row.status == "consented"


def test_contribution_without_consent_is_refused(db):
    Session, queued = db

    async def go(s):
        with pytest.raises(PermissionError):
            await intel.submit_experiences(s, str(uuid.uuid4()), ["Explain Kafka partitions"], "Acme", None, None)
    _run(Session, go)
    assert queued == []


def test_text_is_anonymized_before_it_is_stored(db):
    Session, queued = db
    uid = str(uuid.uuid4())
    _contribute(Session, queued, uid, ["Email me at jane@acme.com or call 555-123-4567 about Kafka partitions"])
    rows = _run(Session, lambda s: _all(s, InterviewExperience))
    assert "jane@acme.com" not in rows[0].question_text and "555-123-4567" not in rows[0].question_text
    assert rows[0].status == "processed"


async def _all(s, model):
    return (await s.execute(select(model))).scalars().all()


def test_patterns_need_three_contributors_and_count_people_not_rows(db):
    Session, queued = db
    a, b, c = (str(uuid.uuid4()) for _ in range(3))
    q = "How would you design a rate limiter for an API?"
    _contribute(Session, queued, a, [q, q, q])  # one person, three times
    _contribute(Session, queued, b, [q])
    shown = _run(Session, lambda s: intel.get_patterns(s, "Acme", "Backend Engineer", "onsite"))
    assert shown["patterns"] == [] and shown["hidden_below_threshold"] >= 1
    _contribute(Session, queued, c, [q])
    shown = _run(Session, lambda s: intel.get_patterns(s, "ACME ", "backend  engineer", "Onsite"))
    assert len(shown["patterns"]) == 1 and shown["patterns"][0]["source_count"] == 3
    assert shown["label"].startswith("RoundMate dataset observation")
    company_wide = _run(Session, lambda s: intel.get_patterns(s, "acme", None, None))
    assert company_wide["patterns"] and company_wide["patterns"][0]["source_count"] == 3


def test_withdrawal_removes_the_contributors_effect(db):
    Session, queued = db
    users = [str(uuid.uuid4()) for _ in range(3)]
    for u in users:
        _contribute(Session, queued, u, ["How would you design a rate limiter for an API?"])
    assert _run(Session, lambda s: intel.get_patterns(s, "acme", "backend engineer", "onsite"))["patterns"]

    async def withdraw(s):
        await intel.set_consent(s, users[0], False, True)
        return await intel.purge_user(s, users[0])
    assert _run(Session, withdraw) == 1
    after = _run(Session, lambda s: intel.get_patterns(s, "acme", "backend engineer", "onsite"))
    assert after["patterns"] == []  # back below the threshold
    patterns = _run(Session, lambda s: _all(s, InterviewQuestionPattern))
    assert all(p.source_count <= 2 for p in patterns)


def test_job_rechecks_consent_so_a_withdrawal_in_between_wins(db):
    Session, queued = db
    uid = str(uuid.uuid4())

    async def go(s):
        await intel.set_consent(s, uid, True, False)
        ids = await intel.submit_experiences(s, uid, ["Explain consistent hashing please"], "Acme", None, None)
        await intel.set_consent(s, uid, False, True)  # withdrawn before the job ran
        return ids
    ids = _run(Session, go)
    res = asyncio.run(intel.process_experience(ids[0]))
    assert res == {"status": "skipped", "reason": "consent_withdrawn"}
    assert _run(Session, lambda s: _all(s, InterviewQuestionPattern)) == []


def test_privacy_data_deletion_purges_contributions(db):
    Session, queued = db
    uid = str(uuid.uuid4())
    _contribute(Session, queued, uid, ["Explain consistent hashing please"])
    from app.core.job_queue import execute_privacy_deletion
    res = asyncio.run(execute_privacy_deletion({"scope": "data", "user_id": uid, "tenant_id": uid}))
    assert "interview_intelligence" in res["stores"]
    assert _run(Session, lambda s: _all(s, InterviewExperience)) == []


def test_company_spellings_share_one_segment(db):
    """'Infosys', 'Infosys Limited' and 'INFOSYS LTD.' are one company: contributions under any spelling count
    together and are found under every spelling."""
    Session, queued = db
    q = "Walk me through how you would migrate a monolith to services"
    for uid, company in zip((str(uuid.uuid4()) for _ in range(3)), ("Infosys Limited", "INFOSYS LTD.", "infosys")):
        _contribute(Session, queued, uid, [q], company=company, role="Developer", stage="technical")
    for spelling in ("Infosys", "Infosys Limited", "Infosys Ltd", "  infosys  pvt. ltd. "):
        shown = _run(Session, lambda s: intel.get_patterns(s, spelling, "Developer", "technical"))
        assert len(shown["patterns"]) == 1 and shown["patterns"][0]["source_count"] == 3, spelling
        assert shown["company_segment"] == "infosys"
    assert intel.normalize_company_segment("Nestlé S.A.") == intel.normalize_company_segment("nestle")
    assert intel.normalize_company_segment("L&T") == "lt"
    assert intel.normalize_company_segment("Limited") == "limited"      # a name that is only a legal word stays
    assert intel.normalize_company_segment(None) == "all"


def _add_companies(Session, records):
    from app.services import company_directory as cd
    _run(Session, lambda s: cd.upsert_companies(s, records))


def test_abbreviations_join_their_company_through_the_directory(db):
    from app.services.company_directory import CompanyRecord
    Session, queued = db
    _add_companies(Session, [
        CompanyRecord("wikidata", "Q1", "Tata Consultancy Services", "tcs.com", None, 100325, ["TCS"]),
        CompanyRecord("wikidata", "Q2", "Touring Club Switzerland", "tcs.ch", None, 100020, ["TCS"]),
        CompanyRecord("wikidata", "Q3", "Larsen & Toubro", "larsentoubro.com", None, 100205, ["L&T", "L&T India"]),
    ])
    q = "Design a payroll system for a large services company"
    for uid, company in zip((str(uuid.uuid4()) for _ in range(3)),
                            ("TCS", "Tata Consultancy Services", "tata consultancy services ltd")):
        _contribute(Session, queued, uid, [q], company=company, role="Developer", stage="technical")
    for spelling in ("TCS", "tcs", "Tata Consultancy Services Limited"):
        shown = _run(Session, lambda s: intel.get_patterns(s, spelling, "Developer", "technical"))
        assert shown["company_segment"] == "tata consultancy services", spelling
        assert shown["patterns"] and shown["patterns"][0]["source_count"] == 3, spelling
    for spelling in ("L&T", "l&t", "Larsen & Toubro", "Larsen & Toubro Limited"):
        assert _run(Session, lambda s: intel.company_segment(s, spelling)) == "larsen toubro", spelling
    # canonical segments stay put when resolved again (stored values are re-resolved by regroup_companies)
    assert _run(Session, lambda s: intel.company_segment(s, "tata consultancy services")) == "tata consultancy services"
    # unknown companies group by their own name
    assert _run(Session, lambda s: intel.company_segment(s, "Zeta Robotics Pvt Ltd")) == "zeta robotics"


def test_company_import_regroups_earlier_contributions(db):
    from app.services.company_directory import CompanyRecord
    Session, queued = db
    q = "How would you plan a metro rail construction schedule"
    users = [str(uuid.uuid4()) for _ in range(3)]
    for uid, company in zip(users, ("L&T", "Larsen & Toubro", "L&T")):     # directory empty: "lt" and "larsen toubro"
        _contribute(Session, queued, uid, [q], company=company, role="Planner", stage="all")
    before = _run(Session, lambda s: intel.get_patterns(s, "Larsen & Toubro", "Planner", None))
    assert before["patterns"] == []                                           # split 2 + 1, below the threshold
    _add_companies(Session, [CompanyRecord("wikidata", "Q3", "Larsen & Toubro", "larsentoubro.com", None, 100205, ["L&T"])])
    stats = _run(Session, intel.regroup_companies)
    assert stats["companies_regrouped"] == 1
    for spelling in ("L&T", "Larsen & Toubro"):
        shown = _run(Session, lambda s: intel.get_patterns(s, spelling, "Planner", None))
        assert shown["patterns"] and shown["patterns"][0]["source_count"] == 3, spelling
