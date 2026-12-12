"""The JD from the Start Session wizard is saved with the session on the server, so session details can show it
on any device."""
import asyncio
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import sessions as api
from app.db.database import Base
from app.db.models import JobDescription, User
from app.schemas.session import SessionCreate, SessionUpdate


@pytest.fixture
def Session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{str(tmp_path / 'jd.db').replace(chr(92), '/')}")

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())
    yield async_sessionmaker(engine, expire_on_commit=False)
    asyncio.run(engine.dispose())


async def _user(db, email):
    u = User(id=uuid.uuid4(), email=email, name="T", password_hash="x")
    db.add(u)
    await db.commit()
    return u


def test_jd_is_saved_updated_and_read_back(Session):
    async def run():
        async with Session() as db:
            me = await _user(db, "me@example.com")
            created = await api.start_session(
                SessionCreate(company_name="Acme", role_name="SDE", job_description="Build APIs in Java."),
                idempotency_key=None, current_user=me, db=db)
            assert created.job_description_id is not None

            got = await api.get_session_job_description(created.id, current_user=me, db=db)
            assert got.description == "Build APIs in Java."

            # Editing the JD later updates the same row, it doesn't pile up new ones.
            await api.update_session(created.id, SessionUpdate(job_description="Build APIs in Kotlin."),
                                     current_user=me, db=db)
            got = await api.get_session_job_description(created.id, current_user=me, db=db)
            assert got.description == "Build APIs in Kotlin."
            assert (await db.execute(select(func.count()).select_from(JobDescription))).scalar() == 1

            # A session started without a JD can get one later.
            bare = await api.start_session(SessionCreate(company_name="B", role_name="R"),
                                           idempotency_key=None, current_user=me, db=db)
            assert (await api.get_session_job_description(bare.id, current_user=me, db=db)).description is None
            await api.update_session(bare.id, SessionUpdate(job_description="  Data role  "), current_user=me, db=db)
            assert (await api.get_session_job_description(bare.id, current_user=me, db=db)).description == "Data role"
    asyncio.run(run())


def test_blank_jd_saves_nothing_and_other_users_cannot_read_it(Session):
    async def run():
        async with Session() as db:
            me = await _user(db, "me@example.com")
            other = await _user(db, "other@example.com")
            blank = await api.start_session(SessionCreate(company_name="A", role_name="R", job_description="   "),
                                            idempotency_key=None, current_user=me, db=db)
            assert blank.job_description_id is None
            mine = await api.start_session(SessionCreate(company_name="A", role_name="R", job_description="Secret JD"),
                                           idempotency_key=None, current_user=me, db=db)
            with pytest.raises(HTTPException) as e:
                await api.get_session_job_description(mine.id, current_user=other, db=db)
            assert e.value.status_code in (403, 404)
    asyncio.run(run())
