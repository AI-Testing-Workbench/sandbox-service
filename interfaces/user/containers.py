"""
用户 REST API 云端沙箱端点。

- 端点薄壳：业务逻辑在应用层（`application.container`），本层仅做参数传递与响应组装。
- 错误由 `AppError` 异常体系抛出，`app.py` 统一映射 HTTP 状态码（v4 §14.10）；
  各端点通过 `responses=` 将可能错误码完整写入 OpenAPI 文档。
- 用户 REST API 不提供 Permanent Delete；该能力仅由管理 API 提供。
"""

from __future__ import annotations

from typing import Optional
from uuid import uuid4

from fastapi import APIRouter

from application import container
from application.blacklist import ensure_user_not_blacklisted
from application.waiting_queue import WaitingQueueError, waiting_queue
from domain.errors import BusinessConflictError, InvalidArgumentError
from application.testagent_sessions import get_session_counts
from domain.models import ContainerType
from domain.models import add_hours_to_iso
from interfaces.common_container_routes import register_container_action_routes
from interfaces.common import api_responses, block_if_maintenance
from interfaces.user.schemas import (
    ContainerIdsResponse,
    ContainerFilesItem,
    ContainerFilesResponse,
    ContainerStatusListResponse,
    ContainerStatusResponse,
    CreateContainerRequest,
    CreateContainerResponse,
    SessionCountResponse,
    WaitingQueueCreateResponse,
    WaitingQueueDeleteRequest,
    WaitingQueueDeleteResponse,
    WaitingQueueUserItem,
)

router = APIRouter(prefix="/user/containers", tags=["用户 API"])


def _to_status_response(view: container.ContainerStatusView) -> ContainerStatusResponse:
    return ContainerStatusResponse(
        service_id=view.service_id,
        api_url=view.api_url,
        api_token=view.api_token,
        file_share_url=view.file_share_url,
        type=view.container_type,
        status=view.status.value,
        git_fin_status=view.git_fin_status,
        endpoint=view.endpoint,
        novnc_url=view.novnc_url,
        started_at=view.started_at,
        expires_at=view.expires_at,
        renew_count=view.renew_count,
        cpu_usage=view.cpu_usage,
        memory_usage=view.memory_usage,
        gitee_user=view.gitee_user,
        gitee_repository=view.gitee_repository,
        gitee_url=view.gitee_url,
        gitee_branch=view.gitee_branch,
        auto_test_id=view.auto_test_id,
        source_business_id=view.source_business_id,
        task_type=view.task_type,
    )


@router.post(
    "",
    response_model=CreateContainerResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 403, 404, 409, 502, 512),
)
async def create_container(request: CreateContainerRequest) -> CreateContainerResponse:
    """创建并启动云端沙箱，固定使用管理员配置的镜像。"""
    await block_if_maintenance(request.user_id, "user_create")
    created = await container.create_container(_create_params(request))
    # 创建成功后实时查询一次端点与启动时间，查询失败按外部依赖错误返回。
    view = await container.get_status(created.service_id)
    return CreateContainerResponse(
        service_id=created.service_id,
        api_url=view.api_url,
        api_token=view.api_token,
        file_share_url=view.file_share_url,
        type=created.container_type.value,
        status=created.status.value,
        endpoint=view.endpoint,
        novnc_url=view.novnc_url,
        started_at=view.started_at,
        expires_at=add_hours_to_iso(created.created_at, created.expiration_hours),
        auto_test_id=view.auto_test_id,
        source_business_id=view.source_business_id,
        task_type=view.task_type,
    )


@router.post(
    "/queue",
    response_model=WaitingQueueCreateResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 403, 404, 409, 502),
)
async def enqueue_container(request: CreateContainerRequest) -> WaitingQueueCreateResponse:
    """提交用户的排队队列请求。"""
    params = _create_params(request)
    service_id = str(uuid4())
    try:
        await container.enqueue_waiting_container(params, service_id)
    except WaitingQueueError as exc:
        if exc.code == "invalid_argument":
            raise InvalidArgumentError(exc.message) from exc
        raise BusinessConflictError(exc.message, code=exc.code) from exc
    return WaitingQueueCreateResponse(service_id=service_id)


@router.get(
    "/queue",
    response_model=list[WaitingQueueUserItem],
    responses=api_responses("成功", 200, 400, 403),
)
async def list_user_waiting_queue(user_id: str) -> list[WaitingQueueUserItem]:
    """查询指定用户的排队队列请求。"""
    if not user_id or not user_id.strip():
        raise InvalidArgumentError("用户 ID 不能为空")
    ensure_user_not_blacklisted(user_id)
    return [
        WaitingQueueUserItem(service_id=item.service_id, waiting_ahead=ahead)
        for item, ahead in waiting_queue.list_user(user_id)
    ]


@router.post(
    "/queue/delete",
    response_model=WaitingQueueDeleteResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 403),
)
async def delete_user_waiting_queue(
    request: WaitingQueueDeleteRequest,
) -> WaitingQueueDeleteResponse:
    """取消指定用户的排队队列请求。"""
    if not request.user_id.strip():
        raise InvalidArgumentError("用户 ID 不能为空")
    ensure_user_not_blacklisted(request.user_id)
    return WaitingQueueDeleteResponse(
        deleted_count=waiting_queue.cancel_user(request.user_id, request.max_count)
    )


def _create_params(request: CreateContainerRequest) -> container.CreateContainerParams:
    return container.CreateContainerParams(
        user_id=request.user_id,
        source_service_id=request.from_,
        skip_git=request.skip_git,
        enable_testagent_auto_start=request.enable_testagent_auto_start,
        explicit_fields=frozenset(request.model_fields_set),
        container_type=request.type,
        gitee_url=request.gitee_url,
        gitee_user=request.gitee_user,
        gitee_repository=request.gitee_repository,
        gitee_branch=request.gitee_branch,
        auto_test_id=request.auto_test_id,
        source_business_id=request.source_business_id,
        task_type=request.task_type,
        image=None,
        authorize_general_account=request.authorize_general_account,
    )


@router.get(
    "",
    response_model=ContainerIdsResponse,
    responses=api_responses("成功", 200, 400, 403),
)
async def query_container_ids(
    user_id: str,
    gitee_user: Optional[str] = None,
    gitee_repository: Optional[str] = None,
    gitee_branch: Optional[str] = None,
    container_type: Optional[ContainerType] = None,
) -> ContainerIdsResponse:
    """按条件查询云端沙箱 ID。"""
    ids = await container.query_container_ids(
        user_id=user_id,
        gitee_user=gitee_user,
        gitee_repository=gitee_repository,
        gitee_branch=gitee_branch,
        container_type=container_type,
    )
    return ContainerIdsResponse(service_ids=ids)


@router.get(
    "/status",
    response_model=ContainerStatusListResponse,
    responses=api_responses("成功", 200, 400, 403),
)
async def query_container_statuses(
    user_id: str,
    gitee_user: Optional[str] = None,
    gitee_repository: Optional[str] = None,
    gitee_branch: Optional[str] = None,
    container_type: Optional[ContainerType] = None,
) -> ContainerStatusListResponse:
    """按条件一次性批量查询云端沙箱状态，避免先查 ID 列表再逐个查询的多轮往返。"""
    views = await container.query_container_statuses(
        user_id=user_id,
        gitee_user=gitee_user,
        gitee_repository=gitee_repository,
        gitee_branch=gitee_branch,
        container_type=container_type,
    )
    return ContainerStatusListResponse(containers=[_to_status_response(view) for view in views])


@router.get(
    "/files",
    response_model=ContainerFilesResponse,
    operation_id="list_user_container_files",
    responses=api_responses("成功", 200, 400, 403, 502),
)
async def list_user_container_files(user_id: str) -> ContainerFilesResponse:
    """查询指定用户的全部文件分享链接。"""
    views = await container.list_user_container_files(user_id)
    return ContainerFilesResponse(
        containers=[
            ContainerFilesItem(
                service_id=view.service_id,
                type=view.container_type,
                status=view.status,
                git_fin_status=view.git_fin_status,
                expires_at=view.expires_at,
                file_share_url=view.file_share_url,
                gitee_user=view.gitee_user,
                gitee_repository=view.gitee_repository,
                gitee_url=view.gitee_url,
                gitee_branch=view.gitee_branch,
            )
            for view in views
        ]
    )


@router.get(
    "/{service_id}",
    response_model=ContainerStatusResponse,
    responses=api_responses("成功", 200, 403, 404, 502),
)
async def get_container_status(service_id: str) -> ContainerStatusResponse:
    """查询指定云端沙箱运行状态。"""
    return _to_status_response(await container.get_status(service_id))


register_container_action_routes(router, operation_id_prefix="user")


@router.get(
    "/{service_id}/sessions/count",
    response_model=SessionCountResponse,
    responses=api_responses("成功", 200, 404, 502),
)
async def count_sessions(service_id: str) -> SessionCountResponse:
    """查询指定云端服务的会话状态计数。"""
    counts = await get_session_counts(service_id)
    return SessionCountResponse(
        total=counts.total,
        idle=counts.idle,
        busy=counts.busy,
        retry=counts.retry,
        unknown=counts.unknown,
    )
