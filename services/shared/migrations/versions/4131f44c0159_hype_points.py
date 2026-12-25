"""hype points

Revision ID: 4131f44c0159
Revises: 87ba54abcb41
Create Date: 2026-12-09 21:02:21.681081
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "4131f44c0159"
down_revision: str | None = "87ba54abcb41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "hype_points",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("stream_id", sa.UUID(), nullable=False),
        sa.Column("window_start", sa.Integer(), nullable=False),
        sa.Column("window_end", sa.Integer(), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("components", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["stream_id"], ["streams.id"], name=op.f("fk_hype_points_stream_id_streams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_hype_points")),
        sa.UniqueConstraint(
            "stream_id", "window_start", name=op.f("uq_hype_points_stream_id_window_start")
        ),
    )


def downgrade() -> None:
    op.drop_table("hype_points")
