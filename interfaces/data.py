"""管理员数据库历史查询 API。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from application import data as data_service
from interfaces.admin.auth import require_admin_access
from interfaces.common import admin_router_responses, api_responses

__all__ = [
    "HistoryRecordResponse",
    "router",
]


class HistoryRecordResponse(BaseModel):
    service_id: str = Field(description="云端沙箱服务 ID")
    container_type: str = Field(description="云端沙箱类型")
    user_id: str = Field(description="用户 ID")
    gitee_user: str = Field(description="码云用户名")
    gitee_repository: str = Field(description="码云仓库")
    gitee_branch: str | None = Field(description="码云分支")
    gitee_url: str = Field(description="码云仓库地址")
    authorize_general_account: bool = Field(description="是否授权通用码云账户")
    created_time: str = Field(description="容器记录创建时间")
    deleted_time: str | None = Field(description="容器记录物理删除时间")


router = APIRouter(
    prefix="/admin/data",
    tags=["管理员 API (数据透视)"],
    dependencies=[Depends(require_admin_access)],
    responses=admin_router_responses(),
)


@router.get(
    "/history",
    response_model=list[HistoryRecordResponse],
    summary="List Container History",
    responses=api_responses("成功", 200),
)
async def list_history() -> list[HistoryRecordResponse]:
    """返回全部创建历史数据。"""
    rows = await data_service.list_history_records()
    return [
        HistoryRecordResponse(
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
