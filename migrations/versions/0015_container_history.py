"""Add container-row lifecycle history.

Revision ID: 15
Revises: 14
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision: str = "15"
down_revision: str | None = "14"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create history and seed snapshots for all retained container rows."""
    op.create_table(
        "history",
        sa.Column("service_id", sa.Text(), nullable=False),
        sa.Column("container_type", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("gitee_user", sa.String(length=128), nullable=False),
        sa.Column("gitee_repository", sa.String(length=128), nullable=False),
        sa.Column("gitee_branch", sa.String(length=128), nullable=True),
        sa.Column("gitee_url", sa.String(length=512), nullable=False),
        sa.Column("authorize_general_account", sa.Boolean(), nullable=False),
        sa.Column("created_time", sa.String(length=32), nullable=False),
        sa.Column("deleted_time", sa.String(length=32), nullable=True),
        sa.PrimaryKeyConstraint("service_id"),
    )
    op.get_bind().execute(
        sa.text(
            "INSERT INTO history ("
            "service_id, container_type, user_id, gitee_user, gitee_repository, "
            "gitee_branch, gitee_url, authorize_general_account, created_time, deleted_time"
            ") SELECT service_id, container_type, user_id, gitee_user, gitee_repository, "
            "gitee_branch, gitee_url, authorize_general_account, created_at, NULL "
            "FROM containers"
        )
    )


def downgrade() -> None:
    """Database downgrades are not supported by this service."""
    raise NotImplementedError("Database downgrades are not supported")
