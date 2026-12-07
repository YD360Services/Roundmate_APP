"""LLD #11: the connection pool fits the Render Postgres connection limit, even during a deploy."""
from app.core.config import Settings

RENDER_MAX_CONNECTIONS = 103   # measured on the production database, 2026-12-07
RESERVED = 3                   # superuser_reserved_connections
HEADROOM = 15                  # alembic, psql, Render's own checks
WORKERS = 2                    # render.yaml startCommand: 2 workers when REDIS_URL is set
INSTANCES_DURING_DEPLOY = 2    # old and new instance overlap during a zero-downtime deploy


def test_pool_fits_database_limit_during_deploy():
    s = Settings(_env_file=None)
    per_worker = s.DB_POOL_SIZE + s.DB_MAX_OVERFLOW
    peak = per_worker * WORKERS * INSTANCES_DURING_DEPLOY
    assert peak <= RENDER_MAX_CONNECTIONS - RESERVED - HEADROOM, peak
