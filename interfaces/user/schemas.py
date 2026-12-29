"""
用户 REST API 请求 / 响应模型。

`POST /user/containers` 请求包含可选字段 `authorize_general_account`（bool，省略时不授权），并支持可选的
码云信息；云端沙箱过期时间和资源限制由服务端管理。用户云端沙箱详情还返回码云用户、仓库、地址和分支信息。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from domain.models import ContainerType
from interfaces.common import (
    ContainerCreateRequestBase,
    ContainerRuntimeResponse,
    ErrorResponse,
)

__all__ = [
    "CreateContainerRequest",
    "CreateContainerResponse",
    "WaitingQueueCreateResponse",
    "WaitingQueueUserItem",
    "WaitingQueueDeleteRequest",
    "WaitingQueueDeleteResponse",
    "ContainerStatusResponse",
    "ContainerStatusListResponse",
    "ContainerIdsResponse",
    "ContainerFilesItem",
    "ContainerFilesResponse",
    "SessionCountResponse",
    "MapContainerRequest",
    "MapContainerResponse",
    "AdminCheckRequest",
    "AdminCheckResponse",
    "ErrorResponse",
]


_USER_CREATE_EXAMPLE: dict[str, Any] = {
    "user_id": "10001",
    "from": "",
    "skip_git": False,
    "enable_testagent_auto_start": True,
    "gitee_user": "test_name",
    "gitee_repository": "test_project",
    "gitee_branch": "develop",
    "gitee_url": "https://github.com",
    "authorize_general_account": True,
}
_USER_CREATE_SCHEMA_EXTRA: dict[str, Any] = {
    "examples": [
        {
            **_USER_CREATE_EXAMPLE,
            **(
                {
                    "auto_test_id": "auto_test_id",
                    "source_business_id": "source_business_id",
                    "task_type": 0,
                }
                if container_type is ContainerType.AUTOTEST_CLOUD
                else {}
            ),
            "type": container_type.value,
        }
        for container_type in ContainerType
    ]
}


class CreateContainerRequest(ContainerCreateRequestBase):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra=_USER_CREATE_SCHEMA_EXTRA,
    )


class CreateContainerResponse(BaseModel):
    service_id: str = Field(description="云端沙箱 ID")
    type: str = Field(
        default="testagent_cloud",
        description="云端沙箱类型：testagent_cloud / testagent_cloud_chrome / autotest_cloud"
    )
    novnc_url: str | None = Field(
        default=None,
        description="Chrome/VNC 类型的 noVNC 地址；SSH-only 类型或 endpoint 不可用时为空",
    )
    status: str = Field(description="云端沙箱状态")
    endpoint: str | None = Field(default=None, description="云端沙箱 SSH 访问端点")
    started_at: str | None = Field(default=None, description="云端沙箱启动时间")
    expires_at: str | None = Field(default=None, description="云端沙箱预计删除时间")
    api_url: str | None = Field(default=None, description="云端沙箱中 TestAgent 的 API 地址")
    api_token: str = Field(default="", description="云端沙箱中 TestAgent 的 API Token")
    file_share_url: str = Field(default="", description="云端沙箱产物共享链接")
    auto_test_id: str | None = Field(description="自动化跑批 auto_test_id")
    source_business_id: str | None = Field(description="自动化跑批 source_business_id")
    task_type: int | None = Field(description="自动化跑批 task_type")


class WaitingQueueCreateResponse(BaseModel):
    service_id: str = Field(description="云端沙箱服务 ID")


class WaitingQueueUserItem(BaseModel):
    service_id: str = Field(description="云端沙箱服务 ID")
    waiting_ahead: int = Field(description="前方的排队数目")


class WaitingQueueDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, description="用户 ID")
    max_count: StrictInt = Field(gt=0, description="待取消的数目")


class WaitingQueueDeleteResponse(BaseModel):
    deleted_count: int = Field(description="实际取消的数目")


class ContainerStatusResponse(ContainerRuntimeResponse):
    gitee_user: str = Field(description="云端沙箱所属的码云用户名")
    gitee_repository: str = Field(description="云端沙箱所属的码云仓库")
    gitee_url: str = Field(description="云端沙箱所属的码云仓库地址")
    gitee_branch: str | None = Field(description="云端沙箱所属的码云仓库分支")


class ContainerStatusListResponse(BaseModel):
    containers: list[ContainerStatusResponse] = Field(description="云端沙箱状态列表")


class ContainerIdsResponse(BaseModel):
    service_ids: list[str] = Field(description="云端沙箱 ID 列表")


class ContainerFilesItem(BaseModel):
    service_id: str = Field(description="云端沙箱服务 ID")
    type: str = Field(description="云端沙箱类型")
    status: str = Field(description="云端沙箱状态")
    expires_at: str | None = Field(description="云端沙箱预计删除时间")
    file_share_url: str = Field(
        description="云端沙箱产物共享链接",
    )
    gitee_user: str = Field(description="码云用户名")
    gitee_repository: str = Field(description="码云仓库")
    gitee_url: str = Field(description="码云仓库地址")
    gitee_branch: str | None = Field(description="码云仓库分支")
    git_fin_status: str = Field(description="Git 初始化最终状态")


class ContainerFilesResponse(BaseModel):
    """用户全部文件分享链接响应。"""

    containers: list[ContainerFilesItem] = Field(description="云端沙箱文件分享链接响应清单")


class SessionCountResponse(BaseModel):
    """OpenCode 会话计数响应。"""

    total: int = Field(description="会话总数")
    idle: int = Field(description="空闲会话数")
    busy: int = Field(description="执行中会话数")
    retry: int = Field(description="等待重试会话数")
    unknown: int = Field(description="无法识别的会话数")


class MapContainerRequest(BaseModel):
    """按用户 ID 和云端沙箱会话 ID 查询云端沙箱映射请求。"""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, description="用户 ID")
    service_id: str = Field(min_length=1, description="云端沙箱会话 ID")


class MapContainerResponse(BaseModel):
    """用户/云端沙箱映射响应。"""

    container_id: str = Field(description="云端沙箱 容器 ID")


class AdminCheckRequest(BaseModel):
    """查询用户管理员身份请求"""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, description="用户 ID")


class AdminCheckResponse(BaseModel):
    """用户管理员身份及云端沙箱创建限制查询响应"""

    admin: bool = Field(description="是否为管理员")
    limit: Literal["user", "repository", "whitelist", "none"] = Field(
        description="云端沙箱创建限制模式"
    )
