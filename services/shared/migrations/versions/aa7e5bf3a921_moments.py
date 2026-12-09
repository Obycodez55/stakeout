"""moments

Revision ID: aa7e5bf3a921
Revises: b7b30cfbc0a0
Create Date: 2026-12-09 06:53:43.917897
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "aa7e5bf3a921"
down_revision: str | None = "b7b30cfbc0a0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "fuser_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("stream_id", sa.UUID(), nullable=False),
        sa.Column("capture_id", sa.Text(), nullable=False),
        sa.Column("window_last_seq", sa.Integer(), nullable=False),
        sa.Column("model_call_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["capture_id"],
            ["capture_sessions.id"],
            name=op.f("fk_fuser_runs_capture_id_capture_sessions"),
        ),
        sa.ForeignKeyConstraint(
            ["model_call_id"],
            ["model_calls.id"],
            name=op.f("fk_fuser_runs_model_call_id_model_calls"),
        ),
        sa.ForeignKeyConstraint(
            ["stream_id"], ["streams.id"], name=op.f("fk_fuser_runs_stream_id_streams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fuser_runs")),
        sa.UniqueConstraint(
            "stream_id",
            "capture_id",
            "window_last_seq",
            name=op.f("uq_fuser_runs_stream_id_capture_id_window_last_seq"),
        ),
    )
    op.create_table(
        "moments",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("stream_id", sa.UUID(), nullable=False),
        sa.Column("stream_time_start", sa.Float(), nullable=False),
        sa.Column("stream_time_end", sa.Float(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("fuser_run_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["fuser_run_id"], ["fuser_runs.id"], name=op.f("fk_moments_fuser_run_id_fuser_runs")
        ),
        sa.ForeignKeyConstraint(
            ["stream_id"], ["streams.id"], name=op.f("fk_moments_stream_id_streams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_moments")),
    )
    op.create_index(
        op.f("ix_moments_stream_id_stream_time_start_id"),
        "moments",
        ["stream_id", "stream_time_start", "id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_moments_stream_id_stream_time_start_id"), table_name="moments")
    op.drop_table("moments")
    op.drop_table("fuser_runs")
