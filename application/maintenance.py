"""
维护规则增删查改及请求时匹配。
"""

from __future__ import annotations

import asyncio
from typing import Any

from domain.errors import InvalidArgumentError
from infra.db import session_scope
from infra.maintenance.base import MaintenanceRule
from infra.maintenance.manager import candidates, match_announcement, parse_values, publish, rule_from_row
from infra.maintenance.repository import MaintenanceRepository
from infra.maintenance.time import now
from infra.repositories import AdminUserRepository, WhitelistUserRepository
from infra.orm import MaintenanceRow

__all__ = [
    "MaintenanceRule", "check_maintenance", "create_rule", "delete_rule", "get_rule",
    "initialize_maintenance", "list_rules", "update_rule",
]

_write_lock = asyncio.Lock()


async def _refresh_snapshot() -> None:
    async with session_scope() as session:
        rows = await MaintenanceRepository(session).list_all()
    publish([rule_from_row(row) for row in rows if row.enabled])


async def initialize_maintenance() -> None:
    await _refresh_snapshot()


async def list_rules() -> list[MaintenanceRule]:
    async with session_scope() as session:
        rows = await MaintenanceRepository(session).list_all()
    return [rule_from_row(row) for row in rows]


async def get_rule(rule_id: int) -> MaintenanceRule | None:
    async with session_scope() as session:
        row = await MaintenanceRepository(session).get(rule_id)
    return None if row is None else rule_from_row(row)


async def create_rule(values: dict[str, Any]) -> MaintenanceRule:
    if not isinstance(values, dict):
        raise InvalidArgumentError("创建规则参数必须为对象")
    permitted = {"type", "enabled", "template", "scope", "announcement"}
    if set(values) - permitted:
        raise InvalidArgumentError("创建规则包含不支持的字段")
    normalized = parse_values(values)
    async with _write_lock:
        async with session_scope() as session:
            row = MaintenanceRow(
                maintenance_type=normalized[0], enabled=normalized[1],
                template=normalized[2], scope=normalized[3], announcement=normalized[4],
            )
            MaintenanceRepository(session).add(row)
            await session.flush()
            result = rule_from_row(row)
        await _refresh_snapshot()
    return result


async def update_rule(rule_id: int, changes: dict[str, Any]) -> MaintenanceRule | None:
    if not changes:
        raise InvalidArgumentError("修改请求不能为空")
    permitted = {"type", "enabled", "template", "scope", "announcement"}
    if set(changes) - permitted:
        raise InvalidArgumentError("修改包含不支持的字段")
    async with _write_lock:
        async with session_scope() as session:
            repository = MaintenanceRepository(session)
            row = await repository.get(rule_id)
            if row is None:
                return None
            current = rule_from_row(row)
            merged = {"type": current.maintenance_type, "enabled": current.enabled, "template": current.template,
                      "scope": current.scope, "announcement": current.announcement}
            merged.update(changes)
            normalized = parse_values(merged)
            row.maintenance_type = normalized[0]
            row.enabled = normalized[1]
            row.template = normalized[2]
            row.scope = normalized[3]
            row.announcement = normalized[4]
            result = rule_from_row(row)
        await _refresh_snapshot()
    return result


async def delete_rule(rule_id: int) -> bool:
    async with _write_lock:
        async with session_scope() as session:
            repository = MaintenanceRepository(session)
            row = await repository.get(rule_id)
            if row is None:
                return False
            await repository.delete(row)
        await _refresh_snapshot()
    return True


async def check_maintenance(user_id: str, api_range: str) -> str | None:
    items = candidates(api_range, now())
    if not items:
        return None
    async with session_scope() as session:
        is_admin = await AdminUserRepository(session).exists(user_id)
        is_whitelisted = False if is_admin else await WhitelistUserRepository(session).exists(user_id)
    user_scope = 2 if is_admin else 1 if is_whitelisted else 0
    return match_announcement(items, user_scope)
