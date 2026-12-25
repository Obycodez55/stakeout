"""triggers

Revision ID: a7c3b6b34931
Revises: 2c06895f4ff9
Create Date: 2026-12-16 08:03:23.880343
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a7c3b6b34931"
down_revision: str | None = "2c06895f4ff9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "triggers",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("stream_id", sa.UUID(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("compiled", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("compiler_version", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("cooldown_s", sa.Integer(), server_default="300", nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("last_fired_stream_time", sa.Float(), nullable=True),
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
            ["stream_id"], ["streams.id"], name=op.f("fk_triggers_stream_id_streams")
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_triggers_user_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_triggers")),
    )
    op.create_index(
        op.f("ix_triggers_user_id_stream_id"), "triggers", ["user_id", "stream_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_triggers_user_id_stream_id"), table_name="triggers")
    op.drop_table("triggers")
