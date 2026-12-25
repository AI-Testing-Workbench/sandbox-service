"""
用户 REST API 用户信息端点。
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter

from application import container, robot, whitelist
from application.blacklist import ensure_user_not_blacklisted
from config import settings
from interfaces.common import (
    GiteeUrlHistoryItem,
    GiteeUrlsRequest,
    GiteeUrlsResponse,
    api_responses,
)
from interfaces.user.schemas import (
    AdminCheckRequest,
    AdminCheckResponse,
    MapContainerRequest,
    MapContainerResponse,
)

__all__ = [
    "router",
]


router = APIRouter(prefix="/user", tags=["用户 API"])


@router.post(
    "/check",
    response_model=AdminCheckResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 403),
)
async def check_admin(request: AdminCheckRequest) -> AdminCheckResponse:
    """查询指定用户是否为管理员及其云端沙箱创建限制模式。"""
    ensure_user_not_blacklisted(request.user_id)
    admin, personal_limit = await whitelist.get_creation_policy(request.user_id)
    limit: Literal["user", "repository", "whitelist", "none"] = (
        settings.container_create_limit_mode
    )
    if admin:
        limit = "none"
    elif personal_limit is not None:
        limit = "whitelist"
    return AdminCheckResponse(admin=admin, limit=limit)


@router.post(
    "/map",
    response_model=MapContainerResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 403, 404),
)
async def map_container(request: MapContainerRequest) -> MapContainerResponse:
    """查询运行中服务的后端 ID；主动 Stop 后、重建前返回 404。"""
    return MapContainerResponse(
        container_id=await container.map_container_id(request.user_id, request.service_id)
    )


@router.post(
    "/gitee-urls",
    response_model=GiteeUrlsResponse,
    status_code=200,
    operation_id="user_list_gitee_urls",
    responses=api_responses("成功", 200, 400),
)
async def list_gitee_urls(request: GiteeUrlsRequest) -> GiteeUrlsResponse:
    """列举指定用户的码云记录。"""
    rows = await robot.list_gitee_urls(request.user_id)
    return GiteeUrlsResponse(
        gitee_urls=[
            GiteeUrlHistoryItem(
                gitee_url=row.gitee_url,
                gitee_branch=row.gitee_branch,
            )
            for row in rows
        ]
    )
