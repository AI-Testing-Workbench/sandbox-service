"""管理员数据透视 API 应用服务。"""

from __future__ import annotations

from dataclasses import dataclass

from infra.db import session_scope
from infra.repositories import HistoryRepository

__all__ = [
    "HistoryRecordView",
    "list_history_records",
]


@dataclass(frozen=True)
class HistoryRecordView:
    service_id: str
    container_type: str
    user_id: str
    gitee_user: str
    gitee_repository: str
    gitee_branch: str | None
    gitee_url: str
    authorize_general_account: bool
    created_time: str
    deleted_time: str | None


async def list_history_records() -> list[HistoryRecordView]:
    """Return every persisted history row in primary-key order."""
    async with session_scope() as session:
        rows = await HistoryRepository(session).list_all()
        return [
            HistoryRecordView(
                service_id=row.service_id,
                container_type=row.container_type,
                user_id=row.user_id,
                gitee_user=row.gitee_user,
                gitee_repository=row.gitee_repository,
                gitee_branch=row.gitee_branch,
                gitee_url=row.gitee_url,
                authorize_general_account=row.authorize_general_account,
                created_time=row.created_time,
                deleted_time=row.deleted_time,
            )
            for row in rows
        ]
