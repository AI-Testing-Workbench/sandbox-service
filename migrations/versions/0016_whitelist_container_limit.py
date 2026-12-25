"""Add per-user container limits to explicit whitelist entries.

Revision ID: 16
Revises: 15
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision: str = "16"
down_revision: str | None = "15"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Add the quota after user_id and backfill retained whitelist users to 3."""
    with op.batch_alter_table("whitelist_users", recreate="always") as batch_op:
        batch_op.add_column(
            sa.Column(
                "container_limit",
                sa.Integer(),
                nullable=False,
                server_default="3",
            )
        )
        batch_op.create_check_constraint(
            "ck_whitelist_users_container_limit_nonnegative",
            "container_limit >= 0",
        )


def downgrade() -> None:
    """Database downgrades are not supported by this service."""
    raise NotImplementedError("Database downgrades are not supported")
