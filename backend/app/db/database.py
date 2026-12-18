import logging
from typing import Any, Dict
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from app.core.config import is_public_host, settings

logger = logging.getLogger("roundmate.database")

class Base(DeclarativeBase):
    pass

# Both are set by setup_database_session() at import time (below), before anything uses them.
engine: AsyncEngine = None  # type: ignore[assignment]
SessionLocal: async_sessionmaker[AsyncSession] = None  # type: ignore[assignment]

def setup_database_session(database_url: str):
    global engine, SessionLocal

    # Normalize Render and cloud PostgreSQL connection strings for asyncpg
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif database_url.startswith("postgresql://") and not database_url.startswith("postgresql+asyncpg://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    is_sqlite = database_url.startswith("sqlite")
    
    # SQLite doesn't support pool_pre_ping or pool size settings in the same way
    connect_args: Dict[str, Any] = {}
    engine_kwargs: Dict[str, Any] = {
        "pool_pre_ping": not is_sqlite,
        "future": True,
    }
    if is_sqlite:
        connect_args["check_same_thread"] = False
    else:
        connect_args["timeout"] = 5
        connect_args["server_settings"] = {
            "statement_timeout": str(settings.DB_STATEMENT_TIMEOUT_MS),
            "lock_timeout": str(settings.DB_LOCK_TIMEOUT_MS),
            "idle_in_transaction_session_timeout": str(settings.DB_IDLE_TRANSACTION_TIMEOUT_MS),
        }
        # The driver's default tries TLS but quietly accepts a plain connection. A database reached over the
        # internet must be encrypted; Render's internal host names never leave its private network.
        if ((settings.ENVIRONMENT or "local").lower() in ("production", "staging")
                and is_public_host(database_url) and "ssl" not in database_url.partition("?")[2]):
            connect_args["ssl"] = "require"
        engine_kwargs["pool_size"] = settings.DB_POOL_SIZE
        engine_kwargs["max_overflow"] = settings.DB_MAX_OVERFLOW
        engine_kwargs["pool_recycle"] = 1800
        engine_kwargs["pool_timeout"] = 30

    engine = create_async_engine(
        database_url,
        connect_args=connect_args,
        **engine_kwargs,
    )
    SessionLocal = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False
    )


async def close_database_pool():
    """Gracefully disposes the SQLAlchemy async engine connection pool on shutdown."""
    global engine
    if engine is not None:
        try:
            await engine.dispose()
            logger.info("Database connection pool disposed cleanly.")
        except Exception as e:
            logger.warning(f"Error disposing database pool: {e}")

# Setup initial primary engine
setup_database_session(settings.DATABASE_URL)

async def verify_and_initialize_db():
    global engine, SessionLocal
    
    async def run_schema_updates(conn):
        import sqlalchemy as sa
        is_sqlite = str(conn.engine.url).startswith("sqlite")
        new_cols = ["introduction", "professional_summary", "career_journey", "strengths", "project_summary"]
        for col in new_cols:
            try:
                async with conn.begin_nested():
                    if is_sqlite:
                        await conn.execute(sa.text(f"ALTER TABLE resumes ADD COLUMN {col} TEXT"))
                    else:
                        await conn.execute(sa.text(f"ALTER TABLE resumes ADD COLUMN IF NOT EXISTS {col} TEXT"))
            except Exception:
                pass
        
        try:
            async with conn.begin_nested():
                if is_sqlite:
                    await conn.execute(sa.text("ALTER TABLE sessions ADD COLUMN summary TEXT"))
                else:
                    await conn.execute(sa.text("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS summary TEXT"))
        except Exception:
            pass

        user_cols = [
            ("active_session_token", "TEXT"),
            ("active_device_type", "TEXT"),
            ("last_active_at", "TIMESTAMP"),
            ("default_model", "VARCHAR(100)")
        ]
        for col_name, col_type in user_cols:
            try:
                async with conn.begin_nested():
                    if is_sqlite:
                        await conn.execute(sa.text(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}"))
                    else:
                        await conn.execute(sa.text(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col_name} {col_type}"))
            except Exception:
                pass


    env_name = (settings.ENVIRONMENT or "local").lower()
    if env_name in ("production", "staging"):
        # Alembic owns the schema here (render.yaml preDeployCommand: alembic upgrade head).
        # No create_all / ad-hoc ALTERs: they hid migration drift (audit §1). Just verify connectivity.
        import sqlalchemy as sa
        async with engine.connect() as conn:
            await conn.execute(sa.text("SELECT 1"))
        logger.info("Database reachable; schema managed by Alembic migrations.")
        return

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await run_schema_updates(conn)
        logger.info("Database tables verified/created (local/test mode).")
    except Exception as e:
        env = (settings.ENVIRONMENT or "local").lower()
        if not settings.DATABASE_URL.startswith("sqlite") and env not in ("production", "staging"):
            logger.warning(f"Primary database connection failed: {e}. Falling back to SQLite in {env} mode...")
            fallback_url = "sqlite+aiosqlite:///./roundmate.db"
            setup_database_session(fallback_url)
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await run_schema_updates(conn)
            logger.info("SQLite fallback database initialized successfully.")
        else:
            logger.error(f"Database initialization failed in {env} mode: {e}")
            raise

async def get_db():
    global SessionLocal
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

