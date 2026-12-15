"""Routing target design (Intelligence Routing LLD Part B).

- model_quality.question_type (B.3/B.4): quality per question type; the unique key becomes
  (task, question_type, model_id). Existing rows become question_type "any", so nothing is lost.
- route_decisions.question_type and .hedged (B.12): replay and SLOs per question type; policy_version widened to
  60 characters for canary versions.
- llm_model_registry.live_eligible and .tier_prior (B.11): which models Auto may use for live answers, and their
  cold-start quality. NULL everywhere = the in-code behavior, so this migration changes no routing on its own.

All additive. Downgrade removes the new columns and restores the old unique key (keeping one row per
(task, model_id): the "any" row).

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-14
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0020"
down_revision: Union[str, None] = "0019"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _cols(table: str) -> set:
    insp = sa.inspect(op.get_bind())
    if table not in set(insp.get_table_names()):
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def _uniques(table: str) -> set:
    return {u["name"] for u in sa.inspect(op.get_bind()).get_unique_constraints(table) if u.get("name")}


def upgrade() -> None:
    mq = _cols("model_quality")
    if mq and "question_type" not in mq:
        with op.batch_alter_table("model_quality") as batch:
            batch.add_column(sa.Column("question_type", sa.String(20), nullable=False, server_default="any"))
    if mq:
        uniques = _uniques("model_quality")
        if "uq_model_quality_task_type_model" not in uniques:
            with op.batch_alter_table("model_quality") as batch:
                if "uq_model_quality_task_model" in uniques:
                    batch.drop_constraint("uq_model_quality_task_model", type_="unique")
                batch.create_unique_constraint("uq_model_quality_task_type_model",
                                               ["task", "question_type", "model_id"])

    rd = _cols("route_decisions")
    if rd:
        with op.batch_alter_table("route_decisions") as batch:
            if "question_type" not in rd:
                batch.add_column(sa.Column("question_type", sa.String(20), nullable=True))
            if "hedged" not in rd:
                batch.add_column(sa.Column("hedged", sa.Boolean(), nullable=False, server_default=sa.false()))
            batch.alter_column("policy_version", existing_type=sa.String(40), type_=sa.String(60),
                               existing_nullable=True)

    reg = _cols("llm_model_registry")
    if reg:
        with op.batch_alter_table("llm_model_registry") as batch:
            if "live_eligible" not in reg:
                batch.add_column(sa.Column("live_eligible", sa.Boolean(), nullable=True))
            if "tier_prior" not in reg:
                batch.add_column(sa.Column("tier_prior", sa.Float(), nullable=True))


def downgrade() -> None:
    reg = _cols("llm_model_registry")
    if reg:
        with op.batch_alter_table("llm_model_registry") as batch:
            if "tier_prior" in reg:
                batch.drop_column("tier_prior")
            if "live_eligible" in reg:
                batch.drop_column("live_eligible")

    rd = _cols("route_decisions")
    if rd:
        with op.batch_alter_table("route_decisions") as batch:
            if "hedged" in rd:
                batch.drop_column("hedged")
            if "question_type" in rd:
                batch.drop_column("question_type")
            batch.alter_column("policy_version", existing_type=sa.String(60), type_=sa.String(40),
                               existing_nullable=True)

    mq = _cols("model_quality")
    if mq and "question_type" in mq:
        op.execute("DELETE FROM model_quality WHERE question_type <> 'any'")
        uniques = _uniques("model_quality")
        with op.batch_alter_table("model_quality") as batch:
            if "uq_model_quality_task_type_model" in uniques:
                batch.drop_constraint("uq_model_quality_task_type_model", type_="unique")
            batch.create_unique_constraint("uq_model_quality_task_model", ["task", "model_id"])
            batch.drop_column("question_type")
