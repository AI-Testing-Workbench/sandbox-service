"""
管理端云端沙箱、孤儿云端沙箱、云端沙箱日志与数量限制 API。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Response
from fastapi.responses import PlainTextResponse

from application import container as container_service
from application import image as image_service
from application.waiting_queue import waiting_queue
from domain.errors import BusinessConflictError, ContainerNotFoundError, InvalidArgumentError
from interfaces.admin.auth import require_admin_access
from interfaces.admin.schemas import (
    AdminContainerListResponse,
    AdminContainerResponse,
    AdminCreateContainerRequest,
    AdminCreateContainerResponse,
    ContainerLimitRequest,
    ContainerLimitResponse,
    ExpirationRequest,
    ExpirationResponse,
    OrphanContainerDeleteRequest,
    OrphanContainerListResponse,
    PodDeleteRequest,
    RenewSettingsRequest,
    RenewSettingsResponse,
    WaitingQueueAdminItem,
    WaitingQueueDeleteRequest,
)
from interfaces.common_container_routes import register_container_action_routes
from interfaces.common import admin_router_responses, api_responses, block_if_maintenance

__all__ = [
    "router",
]

_EXPIRATION_OPENAPI_EXTRA: dict[str, Any] = {
    "requestBody": {"description": "云端沙箱创建后的剩余过期时间 (小时)。"}
}

router = APIRouter(
    prefix="/admin/containers",
    tags=["管理员 API (云端沙箱操作)"],
    dependencies=[Depends(require_admin_access)],
    responses=admin_router_responses(),
)


# 管理端容器接口顺序：创建、批量获取、limit 查询/设置、续期查询/设置、孤儿操作、单项与生命周期操作。
@router.post(
    "",
    response_model=AdminCreateContainerResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 404, 409, 502, 512),
)
async def create_container(request: AdminCreateContainerRequest) -> AdminCreateContainerResponse:
    """创建并启动云端沙箱，包含供管理员使用的完整字段。"""
    if request.from_ and request.replace:
        raise InvalidArgumentError("不能同时使用 from 与 replace 字段")
    await block_if_maintenance(request.user_id, "admin_create")

    full_name = (
        image_service.normalize_full_name(request.image)
        if request.image is not None
        else None
    )
    params = container_service.CreateContainerParams(
        user_id=request.user_id,
        source_service_id=request.from_,
        from_param_admin_flag=bool(request.from_),
        skip_git=request.skip_git,
        enable_testagent_auto_start=request.enable_testagent_auto_start,
        explicit_fields=frozenset(request.model_fields_set),
        image=full_name,
        container_type=request.type,
        gitee_url=request.gitee_url,
        gitee_user=request.gitee_user,
        gitee_repository=request.gitee_repository,
        gitee_branch=request.gitee_branch,
        auto_test_id=request.auto_test_id,
        source_business_id=request.source_business_id,
        task_type=request.task_type,
        expiration_hours=request.expiration_hours,
        authorize_general_account=request.authorize_general_account,
        cpu=request.cpu,
        memory=request.memory,
        cpu_r=request.cpu_r,
        memory_r=request.memory_r,
    )
    if request.replace:
        created = await container_service.replace_container(request.replace, params)
    else:
        created = await container_service.create_container(params)
    view = _container_response(
        await container_service.get_admin_container(created.service_id)
    )
    return AdminCreateContainerResponse(
        **view.model_dump(exclude={"git_fin_status", "service_id", "container_id"}),
        container_id=created.container_id,
        service_id=created.service_id,
    )


@router.get(
    "",
    response_model=AdminContainerListResponse,
    responses=api_responses("成功", 200, 502),
)
async def list_containers() -> AdminContainerListResponse:
    """获取全部云端沙箱，包括业务删除云端沙箱。"""
    return AdminContainerListResponse(
        containers=[
            _container_response(row)
            for row in await container_service.list_admin_containers()
        ]
    )


@router.get(
    "/queue",
    response_model=list[WaitingQueueAdminItem],
    responses=api_responses("成功", 200),
)
async def list_waiting_queue() -> list[WaitingQueueAdminItem]:
    """查询全部创建排队队列请求。"""
    return [
        WaitingQueueAdminItem(
            user_id=item.user_id,
            service_id=item.service_id,
            processing=item.processing,
        )
        for item in waiting_queue.list_all()
    ]


@router.post(
    "/queue/delete",
    status_code=204,
    responses=api_responses("成功 (无内容)", 204, 404, 409),
)
async def delete_waiting_queue_item(request: WaitingQueueDeleteRequest) -> Response:
    """取消指定的排队队列请求。"""
    result = waiting_queue.cancel_one(request.service_id)
    if result == "not_found":
        raise ContainerNotFoundError("排队队列请求不存在")
    if result == "processing":
        raise BusinessConflictError("处理中的排队队列请求不能被取消", code="waiting_queue_processing")
    return Response(status_code=204)


# 静态路径必须声明在动态 service_id 路径之前。
@router.get(
    "/limit",
    response_model=ContainerLimitResponse,
    responses=api_responses("成功", 200),
)
async def get_container_limit() -> ContainerLimitResponse:
    """获取云端沙箱数量、资源和失败容器自动删除配置。"""
    return _limit_response(await container_service.get_container_limit())


@router.post(
    "/limit",
    response_model=ContainerLimitResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400),
)
async def set_container_limit(request: ContainerLimitRequest) -> ContainerLimitResponse:
    """设置云端沙箱数量、资源和失败容器自动删除配置。"""
    if "cpu_r" in request.model_fields_set and request.cpu_r is None:
        raise InvalidArgumentError("cpu_r 必须为正数")
    if "memory_r" in request.model_fields_set and request.memory_r is None:
        raise InvalidArgumentError("memory_r 必须为正整数")
    delete_failed_container = (
        request.delete_failed_container
        if "delete_failed_container" in request.model_fields_set
        else None
    )
    return _limit_response(
        await container_service.set_container_limit(
            request.container_limit,
            cpu=request.cpu,
            memory=request.memory,
            cpu_r=request.cpu_r,
            memory_r=request.memory_r,
            delete_failed_container=delete_failed_container,
        )
    )


@router.get(
    "/renew",
    response_model=RenewSettingsResponse,
    responses=api_responses("成功", 200),
)
async def get_renew_configuration() -> RenewSettingsResponse:
    renew_time, renew_max = await container_service.get_renew_settings()
    return RenewSettingsResponse(renew_time=renew_time, renew_max=renew_max)


@router.post(
    "/renew",
    response_model=RenewSettingsResponse,
    status_code=200,
    responses=api_responses("成功", 200),
)
async def set_renew_configuration(
    request: RenewSettingsRequest,
) -> RenewSettingsResponse:
    renew_time, renew_max = await container_service.set_renew_settings(
        request.renew_time,
        request.renew_max,
    )
    return RenewSettingsResponse(renew_time=renew_time, renew_max=renew_max)


# 静态孤儿容器路径必须声明在动态 service_id 路径之前。
@router.get(
    "/orphans",
    response_model=OrphanContainerListResponse,
    responses=api_responses("成功", 200, 502),
)
async def list_orphan_containers() -> OrphanContainerListResponse:
    """查询未被记录在数据库中的孤儿云端沙箱。"""
    return OrphanContainerListResponse(
        container_ids=await container_service.list_orphan_container_ids()
    )


@router.post(
    "/orphans/delete",
    status_code=204,
    responses=api_responses("成功 (无内容)", 204, 400, 502),
)
async def delete_orphan_containers(request: OrphanContainerDeleteRequest) -> Response:
    """批量删除指定的孤儿云端沙箱。"""
    await container_service.delete_orphan_containers(request.container_ids)
    return Response(status_code=204)


# 按 K8s Pod 名称删除：Pod 名称会被解析回 OpenSandbox 容器 ID，再删除 BatchSandbox，
# 因而不会像直接 `kubectl delete pod` 那样被控制器重建。
@router.post(
    "/k8s/pods/delete",
    status_code=204,
    responses=api_responses("成功 (无内容)", 204, 400, 502),
)
async def delete_k8s_pods(request: PodDeleteRequest) -> Response:
    """按 kubectl 查询到的 Pod 名称物理删除指定云端沙箱。"""
    await container_service.delete_sandboxes_by_pod_names(request.pod_names)
    return Response(status_code=204)


@router.get(
    "/{service_id}",
    response_model=AdminContainerResponse,
    responses=api_responses("成功", 200, 404, 502),
)
async def get_container(service_id: str) -> AdminContainerResponse:
    """查询指定云端沙箱运行状态，包括业务删除云端沙箱。"""
    return _container_response(await container_service.get_admin_container(service_id))


@router.get(
    "/{service_id}/log",
    response_model=None,
    response_class=PlainTextResponse,
    responses=api_responses("成功", 200, 404, 502),
)
async def get_container_log(service_id: str) -> PlainTextResponse:
    """获取指定云端沙箱最新日志。"""
    return PlainTextResponse(content=await container_service.get_container_logs(service_id))


register_container_action_routes(router, operation_id_prefix="admin")


@router.post(
    "/{service_id}/permanent-delete",
    status_code=204,
    responses=api_responses("成功 (无内容)", 204, 404, 502),
)
async def permanent_delete(service_id: str) -> Response:
    """物理删除指定云端沙箱。"""
    await container_service.permanent_delete(service_id)
    return Response(status_code=204)


@router.post(
    "/{service_id}/expiration",
    response_model=ExpirationResponse,
    status_code=200,
    openapi_extra=_EXPIRATION_OPENAPI_EXTRA,
    responses=api_responses("成功", 200, 400, 404, 502),
)
async def set_expiration(service_id: str, request: ExpirationRequest) -> ExpirationResponse:
    """设置指定云端沙箱创建后的剩余过期时间，0 表示永不过期。"""
    view = await container_service.set_expiration(service_id, request.expiration_hours)
    return ExpirationResponse(service_id=view.service_id, expires_at=view.expires_at)


@router.post(
    "/{service_id}/restore",
    status_code=204,
    responses=api_responses("成功 (无内容)", 204, 400, 404, 409, 502),
)
async def restore(service_id: str, request: ExpirationRequest) -> Response:
    """恢复指定业务删除云端沙箱。"""
    await container_service.restore(service_id, request.expiration_hours)
    return Response(status_code=204)


def _container_response(view: container_service.AdminContainerView) -> AdminContainerResponse:
    return AdminContainerResponse(
        service_id=view.service_id,
        api_url=view.api_url,
        api_token=view.api_token,
        file_share_url=view.file_share_url,
        container_id=view.container_id,
        type=view.container_type,
        image=view.image,
        user_id=view.user_id,
        gitee_url=view.gitee_url,
        gitee_user=view.gitee_user,
        gitee_repository=view.gitee_repository,
        gitee_branch=view.gitee_branch,
        created_at=view.created_at,
        expiration_hours=view.expiration_hours,
        renew_count=view.renew_count,
        authorize_general_account=view.authorize_general_account,
        status=view.status.value,
        git_fin_status=view.git_fin_status,
        endpoint=view.endpoint,
        novnc_url=view.novnc_url,
        started_at=view.started_at,
        expires_at=view.expires_at,
        cpu_usage=view.cpu_usage,
        memory_usage=view.memory_usage,
        auto_test_id=view.auto_test_id,
        source_business_id=view.source_business_id,
        task_type=view.task_type,
        deleted_at=view.deleted_at,
        business_deleted=view.business_deleted,
    )


def _limit_response(view: container_service.ContainerLimitView) -> ContainerLimitResponse:
    return ContainerLimitResponse(
        container_limit=view.container_limit,
        cpu=view.cpu,
        memory=view.memory,
        cpu_r=view.cpu_r,
        memory_r=view.memory_r,
        delete_failed_container=view.delete_failed_container,
    )
