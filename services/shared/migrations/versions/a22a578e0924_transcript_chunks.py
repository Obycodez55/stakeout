"""transcript chunks

Revision ID: a22a578e0924
Revises: d3d6e1f27491
Create Date: 2026-12-08 21:34:39.312307
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a22a578e0924"
down_revision: str | None = "d3d6e1f27491"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "transcript_chunks",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("stream_id", sa.UUID(), nullable=False),
        sa.Column("capture_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("stream_time_start", sa.Float(), nullable=False),
        sa.Column("stream_time_end", sa.Float(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("has_speech", sa.Boolean(), nullable=False),
        sa.Column("language", sa.Text(), nullable=True),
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
            name=op.f("fk_transcript_chunks_capture_id_capture_sessions"),
        ),
        sa.ForeignKeyConstraint(
            ["model_call_id"],
            ["model_calls.id"],
            name=op.f("fk_transcript_chunks_model_call_id_model_calls"),
        ),
        sa.ForeignKeyConstraint(
            ["stream_id"], ["streams.id"], name=op.f("fk_transcript_chunks_stream_id_streams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transcript_chunks")),
        sa.UniqueConstraint(
            "stream_id",
            "capture_id",
            "seq",
            name=op.f("uq_transcript_chunks_stream_id_capture_id_seq"),
        ),
    )
    op.add_column("model_calls", sa.Column("audio_seconds", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("model_calls", "audio_seconds")
    op.drop_table("transcript_chunks")
