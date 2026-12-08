"""capture session request id

Revision ID: d3d6e1f27491
Revises: 14c4a50e5ed1
Create Date: 2026-12-08 18:08:18.176794
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d3d6e1f27491"
down_revision: str | None = "14c4a50e5ed1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("capture_sessions", sa.Column("request_id", sa.Text(), nullable=True))
    op.create_index(
        "uq_capture_sessions_request_id",
        "capture_sessions",
        ["request_id"],
        unique=True,
        postgresql_where=sa.text("request_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_capture_sessions_request_id",
        table_name="capture_sessions",
        postgresql_where=sa.text("request_id IS NOT NULL"),
    )
    op.drop_column("capture_sessions", "request_id")
