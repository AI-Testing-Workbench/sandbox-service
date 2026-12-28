"""
指定 REST API 范围的定时维护类型。
"""

from datetime import datetime
from typing import Any

from domain.errors import InvalidArgumentError
from infra.maintenance.base import MaintenanceType
from infra.maintenance.time import parse_iso

API_RANGES = frozenset({"user_create", "admin_create"})


class ApiMaintenanceType(MaintenanceType):
    type_name = "api_maintenance"

    def parse_template(self, template: Any) -> dict[str, Any]:
        if not isinstance(template, dict) or set(template) != {"start_at", "end_at", "api_ranges"}:
            raise InvalidArgumentError("template 必须且只能包含 start_at、end_at、api_ranges")
        start = parse_iso(template["start_at"])
        end = parse_iso(template["end_at"])
        if end <= start:
            raise InvalidArgumentError("维护结束时间必须晚于开始时间")
        if not isinstance(template["api_ranges"], list) or not template["api_ranges"]:
            raise InvalidArgumentError("api_ranges 不能为空")
        ranges = template["api_ranges"]
        if any(not isinstance(item, str) or item not in API_RANGES for item in ranges):
            raise InvalidArgumentError("api_ranges 包含不支持的范围")
        return {
            "start_at": start.isoformat(),
            "end_at": end.isoformat(),
            "api_ranges": list(dict.fromkeys(ranges)),
            "_start": start,
            "_end": end,
        }

    def matches(self, template: Any, api_range: str, now: datetime) -> bool:
        return (
            api_range in template["api_ranges"]
            and template["_start"] <= now <= template["_end"]
        )

    def serialize_template(self, prepared: Any) -> dict[str, Any]:
        return {key: prepared[key] for key in ("start_at", "end_at", "api_ranges")}
