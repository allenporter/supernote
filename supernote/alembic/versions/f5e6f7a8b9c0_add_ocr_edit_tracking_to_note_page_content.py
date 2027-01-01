"""Add OCR edit tracking columns to f_note_page_content

Revision ID: f5e6f7a8b9c0
Revises: f4d5e6f7a8b9
Create Date: 2027-01-01 06:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f5e6f7a8b9c0"
down_revision: str | Sequence[str] | None = "f4d5e6f7a8b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add deferred edit-tracking columns to `f_note_page_content`."""
    op.add_column(
        "f_note_page_content",
        sa.Column("ocr_text", sa.Text(), nullable=True),
    )
    op.add_column(
        "f_note_page_content",
        sa.Column(
            "is_user_edited",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "f_note_page_content",
        sa.Column(
            "text_revision",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "f_note_page_content",
        sa.Column(
            "ocr_newer",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    """Drop edit-tracking columns from `f_note_page_content`."""
    op.drop_column("f_note_page_content", "ocr_newer")
    op.drop_column("f_note_page_content", "text_revision")
    op.drop_column("f_note_page_content", "is_user_edited")
    op.drop_column("f_note_page_content", "ocr_text")
