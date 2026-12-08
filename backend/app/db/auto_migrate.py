"""Apply Alembic migrations when the web service starts (LLD #9 / #50).

Render's Pre-Deploy Command needs a paid instance type. Without it, a deploy that ships a migration would run
new code on the old schema. So in production/staging every web process runs `alembic upgrade head` before it
serves traffic:

- A Postgres advisory lock makes the workers (and a second instance during a zero-downtime deploy) take turns:
  the first applies the migrations, the others find the database already at head (a no-op).
- Alembic runs in a subprocess (its env.py starts its own event loop) with a time limit.
- If the upgrade fails, startup fails. Render then keeps the previous deploy serving, the same outcome as a
  failed pre-deploy command. Nothing is half-served on a schema the code doesn't match.

Turn off with MIGRATE_ON_STARTUP=false (e.g. once a Pre-Deploy Command is configured).
"""
import asyncio
import logging
import os
import sys
import time
from typing import Optional

from app.core.config import settings

logger = logging.getLogger("roundmate.migrations")

# Arbitrary constant shared by every RoundMate process: "rm-migr" in ASCII.
ADVISORY_LOCK_KEY = 0x726D2D6D696772
LOCK_WAIT_S = 300
UPGRADE_TIMEOUT_S = 240
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class MigrationError(RuntimeError):
    pass


def should_migrate() -> bool:
    env = (settings.ENVIRONMENT or "local").lower()
    url = settings.DATABASE_URL or ""
    return (bool(getattr(settings, "MIGRATE_ON_STARTUP", True)) and env in ("production", "staging")
            and url.startswith(("postgres://", "postgresql")))


async def run_alembic_upgrade(timeout_s: float = UPGRADE_TIMEOUT_S) -> str:
    """`alembic upgrade head` in a subprocess. Returns its output tail; raises MigrationError on failure."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "alembic", "upgrade", "head", cwd=BACKEND_DIR,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise MigrationError(f"alembic upgrade head timed out after {timeout_s:.0f}s")
    tail = (out or b"").decode("utf-8", "replace")[-2000:]
    if proc.returncode != 0:
        raise MigrationError(f"alembic upgrade head exited {proc.returncode}: {tail[-500:]}")
    return tail


async def migrate_on_startup(engine=None) -> Optional[str]:
    """Run migrations under the advisory lock. Returns the alembic output tail, or None when skipped."""
    if not should_migrate():
        return None
    import sqlalchemy as sa
    if engine is None:
        from app.db import database as db_module
        engine = db_module.engine
    t0 = time.monotonic()
    async with engine.connect() as conn:
        # pg_try_advisory_lock in a loop: the pool's lock_timeout would cut a blocking pg_advisory_lock short.
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            got = (await conn.execute(sa.text("SELECT pg_try_advisory_lock(:k)"), {"k": ADVISORY_LOCK_KEY})).scalar()
            await conn.commit()
            if got:
                break
            if time.monotonic() > deadline:
                raise MigrationError("timed out waiting for another process's migration")
            await asyncio.sleep(1.0)
        try:
            tail = await run_alembic_upgrade()
        finally:
            await conn.execute(sa.text("SELECT pg_advisory_unlock(:k)"), {"k": ADVISORY_LOCK_KEY})
            await conn.commit()
    applied = [ln.strip() for ln in tail.splitlines() if "Running upgrade" in ln]
    logger.info("[Migrations] database at head in %.1fs (%s)", time.monotonic() - t0,
                f"{len(applied)} applied" if applied else "already current")
    return tail
