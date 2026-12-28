"""
维护规则及维护类型的公共约定。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class MaintenanceRule:
    maintenance_id: int
    maintenance_type: str
    enabled: bool
    template: dict[str, Any]
    scope: int
    announcement: str


class MaintenanceType(ABC):
    type_name: str

    @abstractmethod
    def parse_template(self, template: Any) -> Any:
        """校验模板并转换为匹配所需的数据。"""

    @abstractmethod
    def serialize_template(self, prepared: Any) -> dict[str, Any]:
        """将解析后的模板转换为规范化的 JSON 配置。"""

    @abstractmethod
    def matches(self, template: Any, api_range: str, now: datetime) -> bool:
        """判断解析后的模板是否命中请求上下文。"""
