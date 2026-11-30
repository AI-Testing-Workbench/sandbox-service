"""Move api_token to the user-confirmed physical column position.

Revision ID: 14
Revises: 13
"""

from __future__ import annotations

from alembic import op

revision: str = "14"
down_revision: str | None = "13"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None

_CONTAINER_COLUMNS = (
    "container_id",
    "service_id",
    "container_type",
    "image",
    "user_id",
    "gitee_user",
    "gitee_repository",
    "gitee_branch",
    "gitee_url",
    "authorize_general_account",
    "git_fin_status",
    "auto_test_id",
    "source_business_id",
    "task_type",
    "created_at",
    "expiration_hours",
    "renew_count",
    "deleted_at",
    "stop_at",
    "api_token",
    "file_share_key",
)


def upgrade() -> None:
    """Rebuild containers with api_token after stop_at, preserving existing data."""
    with op.batch_alter_table(
        "containers",
        recreate="always",
        partial_reordering=[_CONTAINER_COLUMNS],
    ):
        pass


def downgrade() -> None:
    """Database downgrades are not supported by this service."""
    raise NotImplementedError("Database downgrades are not supported")
