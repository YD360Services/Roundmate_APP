"""Candidate facts from resumes with provenance (LLD #13, non-negotiable #2)."""
import asyncio
import json
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import CandidateProfile, CandidateProject, Resume, User
from app.services.candidate_facts import (
    candidate_evidence_text,
    extract_resume_facts,
    refresh_profile_from_active_resume,
)

RESUME = """Jane Doe
Senior Data Engineer

Skills
Python, PySpark, SQL | Snowflake, Kafka

Projects
Realtime Fraud Pipeline
- Led the design of a Kafka and PySpark streaming pipeline scoring 2M events/day.
- Built Snowflake models for analysts.
Portfolio Website
Inventory Dashboard
* Developed a React dashboard backed by PostgreSQL.

Education
B.Tech Computer Science
"""


def test_extracts_skills_and_projects_with_source_quotes():
    facts = extract_resume_facts(RESUME)
    skills = {s["value"] for s in facts["skills"]}
    assert {"Python", "PySpark", "SQL", "Snowflake", "Kafka"} <= skills
    names = [p["name"] for p in facts["projects"]]
    assert names == ["Realtime Fraud Pipeline", "Inventory Dashboard"]  # bare title without description is not evidence
    fraud = facts["projects"][0]
    assert fraud["ownership_role"] == "led"
    assert {"Kafka", "PySpark"} <= set(fraud["tech_stack"])
    assert fraud["quote"].startswith("Led the design")  # exact source line kept as provenance


def test_job_title_alone_is_not_project_evidence():
    facts = extract_resume_facts("Staff Engineer at BigCo\nSkills\nGo")
    assert facts["projects"] == []


def test_refresh_replaces_resume_facts_but_keeps_user_confirmed():
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        uid = uuid.uuid4()
        async with Session() as db:
            db.add(User(id=uid, email="jane@example.com", password_hash="x"))
            db.add(Resume(user_id=uid, file_name="cv.pdf", parsed_content=RESUME, is_active=True))
            await db.commit()

            res1 = await refresh_profile_from_active_resume(db, str(uid))
            assert res1["projects"] == 2
            prof = (await db.execute(select(CandidateProfile))).scalar_one()
            db.add(CandidateProject(profile_id=prof.id, user_id=str(uid), project_name="Confirmed Thing",
                                    ownership_role="owner", evidence_source="user_confirmed", summary="s", verified=True))
            await db.commit()

            res2 = await refresh_profile_from_active_resume(db, str(uid))
            projects = (await db.execute(select(CandidateProject))).scalars().all()
            prof = (await db.execute(select(CandidateProfile))).scalar_one()
            facts = json.loads(prof.verified_facts_json)
            evidence = await candidate_evidence_text(db, str(uid))
        assert res2["profile_version"] == 2
        assert sorted(p.project_name for p in projects) == ["Confirmed Thing", "Inventory Dashboard", "Realtime Fraud Pipeline"]
        assert all(not p.verified for p in projects if p.evidence_source == "resume")
        assert all(f["resume_id"] and f["quote"] is not None for f in facts if f["source"] == "resume")
        assert evidence.splitlines()[0].startswith("- Confirmed Thing (role: owner; confirmed)")
        assert "unconfirmed" in evidence
        await engine.dispose()
    asyncio.run(run())
