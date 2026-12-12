"""Migration 0013 seeds the existing admins into admin_emails without duplicating or removing anyone else."""
import importlib.util
import os
import uuid

import sqlalchemy as sa
from alembic import command

from tests.test_migration_drift import _alembic, db_path  # noqa: F401  (fixture)

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "m0013", os.path.join(BACKEND_DIR, "migrations", "versions", "0013_seed_admin_emails.py"))
m0013 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m0013)


def _emails(path):
    with sa.create_engine(f"sqlite:///{path}").connect() as conn:
        return sorted(r[0] for r in conn.execute(sa.text("SELECT email FROM admin_emails")))


def _add(path, email):
    with sa.create_engine(f"sqlite:///{path}").begin() as conn:
        conn.execute(sa.text("INSERT INTO admin_emails (id, email, created_at) VALUES (:i, :e, '2026-01-01')"),
                     {"i": uuid.uuid4().hex, "e": email})


def test_seeds_missing_admins_once_and_downgrade_keeps_others(db_path, monkeypatch):  # noqa: F811
    cfg = _alembic(db_path, monkeypatch)
    command.upgrade(cfg, "0012")
    _add(db_path, "Admin@RoundMate.ai")        # already an admin, different case: not duplicated
    _add(db_path, "someone.else@example.com")  # added in the Admin Console: never touched

    command.upgrade(cfg, "0013")
    after = _emails(db_path)
    assert len(after) == 2 + len(m0013.ADMIN_EMAILS) - 1
    assert "admin@roundmate.ai" not in after and "Admin@RoundMate.ai" in after
    assert all(e in after for e in m0013.ADMIN_EMAILS if e != "admin@roundmate.ai")

    command.downgrade(cfg, "0012")
    command.upgrade(cfg, "0013")  # re-running is safe
    assert _emails(db_path) == after

    command.downgrade(cfg, "0012")
    assert _emails(db_path) == sorted(["Admin@RoundMate.ai", "someone.else@example.com"])
