"""
管理端白名单和管理员清单 API。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response

from application import admin_users, whitelist
from domain.errors import BusinessConflictError
from interfaces.admin.schemas import (
    UserIdRequest,
    UserIdsResponse,
    UserMutationResponse,
    WhitelistUserCreateRequest,
    WhitelistUserLimitRequest,
    WhitelistUserResponse,
)
from interfaces.admin.auth import require_admin_access
from interfaces.common import admin_router_responses, api_responses

__all__ = [
    "router",
]


router = APIRouter(
    prefix="/admin",
    tags=["管理员 API (用户清单操作)"],
    dependencies=[Depends(require_admin_access)],
    responses=admin_router_responses(),
)


# 白名单接口顺序：增加、获取、额度更新、删除
@router.post(
    "/whitelist-users",
    response_model=WhitelistUserResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 409),
)
async def add_whitelist_user(
    request: WhitelistUserCreateRequest,
) -> WhitelistUserResponse:
    """新增白名单用户。"""
    if not await whitelist.add_user(request.user_id, request.container_limit):
        raise BusinessConflictError("用户已在白名单中")
    return WhitelistUserResponse(
        user_id=request.user_id,
        container_limit=request.container_limit,
    )


@router.get(
    "/whitelist-users",
    response_model=list[WhitelistUserResponse],
    responses=api_responses("成功", 200),
)
async def list_whitelist_users() -> list[WhitelistUserResponse]:
    """获取白名单用户。"""
    return [
        WhitelistUserResponse(user_id=user_id, container_limit=container_limit)
        for user_id, container_limit in await whitelist.list_users_with_limits()
    ]


@router.post(
    "/whitelist-users/limit",
    response_model=WhitelistUserResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 404),
)
async def set_whitelist_user_limit(
    request: WhitelistUserLimitRequest,
) -> WhitelistUserResponse:
    """修改白名单用户。"""
    await whitelist.set_container_limit(request.user_id, request.container_limit)
    return WhitelistUserResponse(
        user_id=request.user_id,
        container_limit=request.container_limit,
    )


@router.post(
    "/whitelist-users/delete",
    status_code=204,
    responses=api_responses("成功 (无内容)", 204, 404),
)
async def delete_whitelist_user(request: UserIdRequest) -> Response:
    """删除白名单用户。"""
    await whitelist.remove_user(request.user_id)
    return Response(status_code=204)


# 管理员清单接口顺序：增加、获取、删除
@router.post(
    "/admin-users",
    response_model=UserMutationResponse,
    status_code=200,
    responses=api_responses("成功", 200, 409),
)
async def add_admin_user(request: UserIdRequest) -> UserMutationResponse:
    """新增管理员清单用户。"""
    if not await admin_users.add_user(request.user_id):
        raise BusinessConflictError("用户已在管理员清单中")
    return UserMutationResponse(user_id=request.user_id)


@router.get(
    "/admin-users",
    response_model=UserIdsResponse,
    responses=api_responses("成功", 200),
)
async def list_admin_users() -> UserIdsResponse:
    """获取管理员清单。"""
    return UserIdsResponse(user_ids=await admin_users.list_users())


@router.post(
    "/admin-users/delete",
    status_code=204,
    responses=api_responses("成功 (无内容)", 204, 404),
)
async def delete_admin_user(request: UserIdRequest) -> Response:
    """删除管理员清单用户。"""
    await admin_users.remove_user(request.user_id)
    return Response(status_code=204)
