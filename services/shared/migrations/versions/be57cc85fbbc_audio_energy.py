"""audio energy

Revision ID: be57cc85fbbc
Revises: 33a1eebcf37a
Create Date: 2026-12-09 15:33:05.359154
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "be57cc85fbbc"
down_revision: str | None = "33a1eebcf37a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "audio_energy",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("stream_id", sa.UUID(), nullable=False),
        sa.Column("capture_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("stream_time_start", sa.Float(), nullable=False),
        sa.Column("rms_db", postgresql.ARRAY(sa.Float()), nullable=False),
        sa.Column("peak_db", sa.Float(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["capture_id"],
            ["capture_sessions.id"],
            name=op.f("fk_audio_energy_capture_id_capture_sessions"),
        ),
        sa.ForeignKeyConstraint(
            ["stream_id"], ["streams.id"], name=op.f("fk_audio_energy_stream_id_streams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audio_energy")),
        sa.UniqueConstraint(
            "stream_id", "capture_id", "seq", name=op.f("uq_audio_energy_stream_id_capture_id_seq")
        ),
    )


def downgrade() -> None:
    op.drop_table("audio_energy")
