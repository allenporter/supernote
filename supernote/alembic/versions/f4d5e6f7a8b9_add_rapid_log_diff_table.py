"""add rapid log diff table

Revision ID: f4d5e6f7a8b9
Revises: f3c4d5e6f7a8
Create Date: 2026-11-29 23:48:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4d5e6f7a8b9"
down_revision: str | Sequence[str] | None = "f3c4d5e6f7a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create `f_rapid_log_diff` append-only diff ledger table and indexes."""
    op.create_table(
        "f_rapid_log_diff",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("timestamp_ms", sa.BigInteger(), nullable=False),
        sa.Column("file_id", sa.BigInteger(), nullable=False),
        sa.Column("page_id", sa.String(), nullable=False),
        sa.Column("page_index", sa.Integer(), nullable=False),
        sa.Column("change_type", sa.String(length=32), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("previous_text", sa.Text(), nullable=True),
        sa.Column("parent_text", sa.Text(), nullable=True),
        sa.Column("before_state", sa.String(length=32), nullable=True),
        sa.Column("after_state", sa.String(length=32), nullable=True),
        sa.Column("before_starred", sa.Boolean(), nullable=False),
        sa.Column("after_starred", sa.Boolean(), nullable=False),
        sa.Column("before_cancelled", sa.Boolean(), nullable=False),
        sa.Column("after_cancelled", sa.Boolean(), nullable=False),
        sa.Column("line_number", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "id"),
    )
    op.create_index(
        "ix_f_rapid_log_diff_user_ts",
        "f_rapid_log_diff",
        ["user_id", "timestamp_ms"],
        unique=False,
    )
    op.create_index(
        "ix_f_rapid_log_diff_user_file_ts",
        "f_rapid_log_diff",
        ["user_id", "file_id", "timestamp_ms"],
        unique=False,
    )


def downgrade() -> None:
    """Drop `f_rapid_log_diff` table and indexes."""
    op.drop_index("ix_f_rapid_log_diff_user_file_ts", table_name="f_rapid_log_diff")
    op.drop_index("ix_f_rapid_log_diff_user_ts", table_name="f_rapid_log_diff")
    op.drop_table("f_rapid_log_diff")
