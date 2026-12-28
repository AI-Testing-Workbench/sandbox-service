"""
维护规则的简单执行快照。
"""

from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any

from domain.errors import InvalidArgumentError
from infra.maintenance.base import MaintenanceRule, MaintenanceType
from infra.maintenance.scope import matches, validate_scope
from infra.maintenance.types import REGISTRY


@dataclass(frozen=True, slots=True)
class SnapshotRule:
    rule: MaintenanceRule
    implementation: MaintenanceType
    prepared_template: Any


_snapshot: tuple[SnapshotRule, ...] = ()


def rule_from_row(row: Any) -> MaintenanceRule:
    implementation = REGISTRY.get(row.maintenance_type)
    if implementation is None:
        raise InvalidArgumentError("不支持的维护类型")
    try:
        template = json.loads(row.template)
    except (TypeError, json.JSONDecodeError) as exc:
        raise InvalidArgumentError("维护模板不是合法 JSON") from exc
    prepared = implementation.parse_template(template)
    if not isinstance(row.enabled, bool):
        raise InvalidArgumentError("enabled 必须为布尔值")
    validate_scope(row.scope)
    if not isinstance(row.announcement, str):
        raise InvalidArgumentError("announcement 必须为字符串")
    return MaintenanceRule(
        row.maintenance_id, row.maintenance_type, row.enabled,
        implementation.serialize_template(prepared),
        row.scope, row.announcement,
    )


def parse_values(values: dict[str, Any]) -> tuple[str, bool, str, int, str]:
    type_name = values.get("type")
    if not isinstance(type_name, str):
        raise InvalidArgumentError("不支持的维护类型")
    implementation = REGISTRY.get(type_name)
    if implementation is None:
        raise InvalidArgumentError("不支持的维护类型")
    enabled = values.get("enabled")
    if not isinstance(enabled, bool):
        raise InvalidArgumentError("enabled 必须为布尔值")
    scope = validate_scope(values.get("scope"))
    announcement = values.get("announcement", "")
    if not isinstance(announcement, str):
        raise InvalidArgumentError("announcement 必须为字符串")
    prepared = implementation.parse_template(values.get("template"))
    public_template = implementation.serialize_template(prepared)
    return type_name, enabled, json.dumps(public_template, ensure_ascii=False), scope, announcement.strip()


def publish(rules: list[MaintenanceRule]) -> None:
    global _snapshot
    prepared: list[SnapshotRule] = []
    for rule in sorted(rules, key=lambda item: item.maintenance_id):
        if not rule.enabled:
            continue
        implementation = REGISTRY.get(rule.maintenance_type)
        if implementation is None:
            raise InvalidArgumentError("不支持的维护类型")
        value = implementation.parse_template(rule.template)
        prepared.append(SnapshotRule(rule, implementation, value))
    _snapshot = tuple(prepared)


def candidates(api_range: str, current: datetime) -> tuple[SnapshotRule, ...]:
    return tuple(item for item in _snapshot if item.implementation.matches(item.prepared_template, api_range, current))


def match_announcement(items: tuple[SnapshotRule, ...], user_scope: int) -> str | None:
    for item in items:
        if matches(item.rule.scope, user_scope):
            return item.rule.announcement
    return None
