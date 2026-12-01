"""Add the derived ``usage_rollups`` reporting table (Phase 6).

Revision ID: 0006_usage_rollups
Revises: 0005_seed_model_pricing
Create Date: 2026-11-26

The hourly worker aggregates ``usage_events`` into per-user/per-model windows so
dashboards can read cheap summaries. This table is a derived reporting cache:
it is fully rebuildable from ``usage_events`` and is never authoritative for
billing. Only counts, token totals, and cost are stored -- never prompt or
completion content. The unique key makes the hourly upsert idempotent.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_usage_rollups"
down_revision: str | None = "0005_seed_model_pricing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NOW = sa.text("now()")
ZERO = sa.text("0")


def _uuid_pk() -> sa.Column:
    return sa.Column(
        "id",
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        nullable=False,
        server_default=sa.text("gen_random_uuid()"),
    )


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
    ]


def upgrade() -> None:
    op.create_table(
        "usage_rollups",
        _uuid_pk(),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_count", sa.Integer(), nullable=False, server_default=ZERO),
        sa.Column("error_count", sa.Integer(), nullable=False, server_default=ZERO),
        sa.Column("prompt_tokens", sa.BigInteger(), nullable=False, server_default=ZERO),
        sa.Column("completion_tokens", sa.BigInteger(), nullable=False, server_default=ZERO),
        sa.Column("total_tokens", sa.BigInteger(), nullable=False, server_default=ZERO),
        sa.Column("cost_microcredits", sa.BigInteger(), nullable=False, server_default=ZERO),
        *_timestamps(),
        sa.UniqueConstraint(
            "user_id",
            "model",
            "window_start",
            name="uq_usage_rollups_user_model_window",
        ),
        sa.CheckConstraint("request_count >= 0", name="request_count_nonnegative"),
        sa.CheckConstraint("error_count >= 0", name="error_count_nonnegative"),
        sa.CheckConstraint("prompt_tokens >= 0", name="prompt_tokens_nonnegative"),
        sa.CheckConstraint("completion_tokens >= 0", name="completion_tokens_nonnegative"),
        sa.CheckConstraint("total_tokens >= 0", name="total_tokens_nonnegative"),
        sa.CheckConstraint("cost_microcredits >= 0", name="cost_nonnegative"),
    )
    op.create_index(
        "ix_usage_rollups_window",
        "usage_rollups",
        ["window_start", "window_end"],
    )
    op.create_index(
        "ix_usage_rollups_user_window",
        "usage_rollups",
        ["user_id", "window_start"],
    )


def downgrade() -> None:
    op.drop_index("ix_usage_rollups_user_window", table_name="usage_rollups")
    op.drop_index("ix_usage_rollups_window", table_name="usage_rollups")
    op.drop_table("usage_rollups")
