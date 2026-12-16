"""trigger evaluations

Revision ID: ca4687832cf8
Revises: a7c3b6b34931
Create Date: 2026-12-16 08:16:48.824765
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "ca4687832cf8"
down_revision: str | None = "a7c3b6b34931"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "trigger_evaluations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("stream_id", sa.UUID(), nullable=False),
        sa.Column("capture_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("stream_time_start", sa.Float(), nullable=False),
        sa.Column("decisions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("model_call_ids", postgresql.ARRAY(sa.UUID()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["capture_id"],
            ["capture_sessions.id"],
            name=op.f("fk_trigger_evaluations_capture_id_capture_sessions"),
        ),
        sa.ForeignKeyConstraint(
            ["stream_id"], ["streams.id"], name=op.f("fk_trigger_evaluations_stream_id_streams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trigger_evaluations")),
        sa.UniqueConstraint(
            "stream_id",
            "capture_id",
            "seq",
            name=op.f("uq_trigger_evaluations_stream_id_capture_id_seq"),
        ),
    )


def downgrade() -> None:
    op.drop_table("trigger_evaluations")
