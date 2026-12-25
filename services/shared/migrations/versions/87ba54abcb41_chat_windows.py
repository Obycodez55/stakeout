"""chat_windows

Revision ID: 87ba54abcb41
Revises: be57cc85fbbc
Create Date: 2026-12-09 15:34:47.456991
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "87ba54abcb41"
down_revision: str | None = "be57cc85fbbc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_windows",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("stream_id", sa.UUID(), nullable=False),
        sa.Column("window_start", sa.Integer(), nullable=False),
        sa.Column("window_end", sa.Integer(), nullable=False),
        sa.Column("chat_available", sa.Boolean(), nullable=False),
        sa.Column("message_count", sa.Integer(), nullable=False),
        sa.Column("unique_authors", sa.Integer(), nullable=False),
        sa.Column("emote_count", sa.Integer(), nullable=False),
        sa.Column("top_emotes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("top_tokens", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("sample", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["stream_id"], ["streams.id"], name=op.f("fk_chat_windows_stream_id_streams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_windows")),
        sa.UniqueConstraint(
            "stream_id", "window_start", name=op.f("uq_chat_windows_stream_id_window_start")
        ),
    )


def downgrade() -> None:
    op.drop_table("chat_windows")
