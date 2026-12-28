"""
管理员维护规则请求和响应模型。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt


class MaintenanceCreateRequest(BaseModel):
    """创建维护规则请求。"""

    model_config = ConfigDict(extra="forbid")

    maintenance_type: str = Field(alias="type", min_length=1, description="维护规则类型")
    enabled: StrictBool = Field(description="是否启用规则")
    template: dict[str, Any] = Field(description="维护规则模板内容")
    scope: StrictInt = Field(description="作用域")
    announcement: str = Field(default="", description="维护公告")


class MaintenanceUpdateRequest(BaseModel):
    """更新维护规则请求。"""

    model_config = ConfigDict(extra="forbid")

    maintenance_type: str | None = Field(
        default=None, alias="type", min_length=1, description="维护规则类型"
    )
    enabled: StrictBool | None = Field(default=None, description="是否启用规则")
    template: dict[str, Any] | None = Field(default=None, description="维护规则模板内容")
    scope: StrictInt | None = Field(default=None, description="作用域")
    announcement: str | None = Field(default=None, description="维护公告")


class MaintenanceResponse(BaseModel):
    """维护规则响应。"""

    maintenance_id: int = Field(alias="id")
    maintenance_type: str = Field(alias="type")
    enabled: bool
    template: dict[str, Any]
    scope: int
    announcement: str
