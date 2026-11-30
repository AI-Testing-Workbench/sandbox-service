"""Remove the retired Evaluation default image setting.

Revision ID: 13
Revises: 12
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision: str = "13"
down_revision: str | None = "12"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Delete only the retired Evaluation default-image setting row."""
    op.get_bind().execute(
        text("DELETE FROM settings WHERE key = 'default_image_evaluation_cloud'")
    )


def downgrade() -> None:
    """Database downgrades are not supported by this service."""
    raise NotImplementedError("Database downgrades are not supported")
