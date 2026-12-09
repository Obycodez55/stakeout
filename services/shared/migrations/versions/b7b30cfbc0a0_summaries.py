"""summaries

Revision ID: b7b30cfbc0a0
Revises: a22a578e0924
Create Date: 2026-12-09 05:38:14.829409
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7b30cfbc0a0"
down_revision: str | None = "a22a578e0924"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "summaries",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("stream_id", sa.UUID(), nullable=False),
        sa.Column("capture_id", sa.Text(), nullable=False),
        sa.Column("level", sa.Text(), nullable=False),
        sa.Column("range_start", sa.Float(), nullable=False),
        sa.Column("range_end", sa.Float(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("has_speech", sa.Boolean(), nullable=False),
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
            name=op.f("fk_summaries_capture_id_capture_sessions"),
        ),
        sa.ForeignKeyConstraint(
            ["model_call_id"],
            ["model_calls.id"],
            name=op.f("fk_summaries_model_call_id_model_calls"),
        ),
        sa.ForeignKeyConstraint(
            ["stream_id"], ["streams.id"], name=op.f("fk_summaries_stream_id_streams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_summaries")),
        sa.UniqueConstraint(
            "stream_id",
            "level",
            "range_start",
            name=op.f("uq_summaries_stream_id_level_range_start"),
        ),
    )


def downgrade() -> None:
    op.drop_table("summaries")
