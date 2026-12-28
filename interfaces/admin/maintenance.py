"""
管理员维护规则 API。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Response

from domain.errors import InvalidArgumentError, UserNotFoundError
from application import maintenance
from interfaces.admin.auth import require_admin_access
from interfaces.admin.maintenance_schemas import (
    MaintenanceCreateRequest,
    MaintenanceResponse,
    MaintenanceUpdateRequest,
)
from interfaces.common import admin_router_responses, api_responses

__all__ = ["router"]

router = APIRouter(
    prefix="/admin/maintenance",
    tags=["管理员 API (系统维护)"],
    dependencies=[Depends(require_admin_access)],
    responses=admin_router_responses(),
)


def _response(rule: maintenance.MaintenanceRule) -> MaintenanceResponse:
    return MaintenanceResponse(
        id=rule.maintenance_id,
        type=rule.maintenance_type,
        enabled=rule.enabled,
        template=rule.template,
        scope=rule.scope,
        announcement=rule.announcement,
    )


@router.get("", response_model=list[MaintenanceResponse], responses=api_responses("成功", 200))
async def list_maintenance() -> list[MaintenanceResponse]:
    return [_response(rule) for rule in await maintenance.list_rules()]


@router.post("", response_model=MaintenanceResponse, status_code=200,
             responses=api_responses("成功", 200, 400))
async def create_maintenance(request: MaintenanceCreateRequest) -> MaintenanceResponse:
    rule = await maintenance.create_rule(request.model_dump(by_alias=True))
    return _response(rule)


@router.get("/{id}", response_model=MaintenanceResponse,
            responses=api_responses("成功", 200, 404))
async def get_maintenance(maintenance_id: int = Path(alias="id", gt=0)) -> MaintenanceResponse:
    rule = await maintenance.get_rule(maintenance_id)
    if rule is None:
        raise UserNotFoundError("维护规则不存在")
    return _response(rule)


@router.post("/{id}", response_model=MaintenanceResponse, status_code=200,
             responses=api_responses("成功", 200, 400, 404))
async def update_maintenance(
    request: MaintenanceUpdateRequest,
    maintenance_id: int = Path(alias="id", gt=0),
) -> MaintenanceResponse:
    changes = request.model_dump(exclude_unset=True, by_alias=True)
    if not changes or any(value is None for value in changes.values()):
        raise InvalidArgumentError("修改请求不能为空，且字段不能为 null")
    rule = await maintenance.update_rule(maintenance_id, changes)
    if rule is None:
        raise UserNotFoundError("维护规则不存在")
    return _response(rule)


@router.post("/{id}/delete", status_code=204,
             responses=api_responses("成功 (无内容)", 204, 404))
async def delete_maintenance(maintenance_id: int = Path(alias="id", gt=0)) -> Response:
    if not await maintenance.delete_rule(maintenance_id):
        raise UserNotFoundError("维护规则不存在")
    return Response(status_code=204)
