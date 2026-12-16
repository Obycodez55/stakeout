"""count unreachable push endpoints

Revision ID: 1f626cad89ef
Revises: 76e7eef928a4
Create Date: 2026-12-16 14:55:26.158596
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "1f626cad89ef"
down_revision: str | None = "76e7eef928a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "push_subscriptions",
        sa.Column("unreachable_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("push_subscriptions", "unreachable_count")
