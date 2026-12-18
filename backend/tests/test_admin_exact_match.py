"""An admin is matched by exact email, never by LIKE.

"_" and "%" are legal in the part before the @. With ILIKE, the owner of john_doe@example.com counted as the
admin john.doe@example.com, because "_" matches any character."""
import asyncio
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.platform_health import require_admin_session
from app.core.deps import user_is_admin
from app.db.database import Base
from app.db.models import AdminEmail, User
from app.services.entitlements import is_admin

TOKEN = "dddddddd-4444-4444-8444-00000000000%d"


@pytest.mark.parametrize("email,expected", [
    ("john.doe@example.com", True), ("JOHN.DOE@example.com", True),
    ("john_doe@example.com", False), ("%@example.com", False), ("john%@example.com", False),
])
def test_only_the_exact_address_is_admin(email, expected, monkeypatch):
    monkeypatch.setattr("app.core.config.settings.INITIAL_ADMIN_EMAILS", "")

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            user = User(id=uuid.uuid4(), email=email, password_hash="x", active_session_token=TOKEN % 1)
            db.add_all([user, AdminEmail(email="John.Doe@example.com")])   # mixed case, as an old row may be
            await db.commit()
            assert await user_is_admin(user, db) is expected
            assert await is_admin(db, email) is expected
            if expected:
                assert await require_admin_session(f"Bearer {TOKEN % 1}", db) == email.lower()
            else:
                with pytest.raises(HTTPException) as denied:
                    await require_admin_session(f"Bearer {TOKEN % 1}", db)
                assert denied.value.status_code == 403
        await engine.dispose()
    asyncio.run(run())
