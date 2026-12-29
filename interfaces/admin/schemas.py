"""
管理 REST API 请求 / 响应模型。
"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt

from config import Constants, MAX_CONTAINER_EXPIRATION_HOURS, settings
from domain.models import ContainerType
from interfaces.common import (
    ContainerCreateRequestBase,
    ContainerRuntimeResponse,
    ErrorResponse,
    ExpirationRequest,
    ExpirationResponse,
)

__all__ = [
    "ErrorResponse",
    "ImageReferenceRequest",
    "ImageDeleteRequest",
    "SetDefaultImageRequest",
    "ImageListItem",
    "ImageListResponse",
    "DefaultImageResponse",
    "UserIdRequest",
    "UserIdsResponse",
    "UserMutationResponse",
    "WhitelistUserCreateRequest",
    "WhitelistUserLimitRequest",
    "WhitelistUserResponse",
    "AdminCreateContainerRequest",
    "AdminCreateContainerResponse",
    "AdminContainerResponse",
    "AdminContainerListResponse",
    "OrphanContainerListResponse",
    "OrphanContainerDeleteRequest",
    "PodDeleteRequest",
    "AdminStateResponse",
    "ExpirationRequest",
    "ExpirationResponse",
    "ContainerLimitRequest",
    "ContainerLimitResponse",
    "RenewSettingsRequest",
    "RenewSettingsResponse",
    "WaitingQueueAdminItem",
    "WaitingQueueDeleteRequest",
]


class ImageReferenceRequest(BaseModel):
    """镜像注册表相关请求"""

    full_name: str = Field(min_length=1, description="完整镜像名称")


class ImageDeleteRequest(ImageReferenceRequest):
    """删除镜像请求"""

    also_registry: bool = Field(default=True, description="是否同步删除注册表中的镜像")


class SetDefaultImageRequest(ImageReferenceRequest):
    """设置默认镜像请求"""

    type: ContainerType = Field(
        default=ContainerType.TESTAGENT_CLOUD,
        description="云端沙箱类型：testagent_cloud / testagent_cloud_chrome / autotest_cloud",
    )


class ImageListItem(BaseModel):
    """镜像基本属性字段"""

    id: str = Field(description="镜像 ID")
    full_name: str = Field(description="完整镜像名称")
    registry: str = Field(description="镜像注册表")
    namespace: str = Field(description="镜像命名空间")
    name: str = Field(description="镜像名称")
    version: str = Field(description="镜像版本")
    created_at: Optional[str] = Field(default=None, description="镜像创建时间")
    size: int = Field(description="镜像大小，单位为字节")
    status: str = Field(description="镜像状态")


class ImageListResponse(BaseModel):
    """镜像清单响应"""

    images: list[ImageListItem] = Field(description="本地镜像清单")


class DefaultImageResponse(BaseModel):
    """默认镜像响应"""

    full_name: Optional[str] = Field(default=None, description="当前的默认镜像，未设置时为空")
    type: str = Field(
        default=ContainerType.TESTAGENT_CLOUD.value,
        description="云端沙箱类型：testagent_cloud / testagent_cloud_chrome / autotest_cloud",
    )


class UserIdRequest(BaseModel):
    """用户清单变更请求"""

    user_id: str = Field(min_length=1, description="用户 ID")


class UserIdsResponse(BaseModel):
    """用户清单响应"""

    user_ids: list[str] = Field(description="用户 ID 列表")


class UserMutationResponse(BaseModel):
    """新增用户清单响应"""

    user_id: str = Field(description="用户 ID")


class WhitelistUserCreateRequest(BaseModel):
    """新增白名单用户"""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, description="用户 ID")
    container_limit: StrictInt = Field(
        default=Constants.WHITELIST_USER_DEFAULT_CONTAINER_LIMIT.value,
        ge=0,
        description="白名单用户可用的沙箱服务创建数目",
    )


class WhitelistUserLimitRequest(BaseModel):
    """修改白名单用户"""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, description="用户 ID")
    container_limit: StrictInt = Field(
        ge=0,
        description="白名单用户可用的沙箱服务创建数目",
    )


class WhitelistUserResponse(BaseModel):
    """获取白名单用户"""

    user_id: str = Field(description="用户 ID")
    container_limit: int = Field(description="白名单用户可用的沙箱服务创建数目")


_ADMIN_CREATE_EXAMPLE: dict[str, Any] = {
    "user_id": "10001",
    "image": "localhost:5000/testagent/app:v1",
    "from": "",
    "replace": "",
    "skip_git": False,
    "enable_testagent_auto_start": True,
    "gitee_user": "test_name",
    "gitee_repository": "test_project",
    "gitee_branch": "develop",
    "gitee_url": "https://github.com",
    "expiration_hours": settings.container_default_expiration_hours,
    "authorize_general_account": False,
    "cpu": 1,
    "memory": 1,
    "cpu_r": 1,
    "memory_r": 1,
}
_ADMIN_CREATE_SCHEMA_EXTRA: dict[str, Any] = {
    "examples": [
        {
            **_ADMIN_CREATE_EXAMPLE,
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


class AdminCreateContainerRequest(ContainerCreateRequestBase):
    """管理员创建云端沙箱请求"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra=_ADMIN_CREATE_SCHEMA_EXTRA,
    )

    image: Optional[str] = Field(
        default=None,
        min_length=1,
        description="完整镜像名称，省略时将使用默认镜像",
    )
    replace: str = Field(
        default="",
        description="待被替换云端沙箱的服务 ID",
    )
    expiration_hours: Optional[int] = Field(
        default=settings.container_default_expiration_hours,
        ge=0,
        le=MAX_CONTAINER_EXPIRATION_HOURS,
        description="云端沙箱创建后的剩余过期时间，0 表示永不过期",
    )
    cpu: Optional[float] = Field(default=None, gt=0, description="CPU 最大限制核数")
    memory: Optional[int] = Field(default=None, gt=0, description="内存最大限制大小，单位 Gi")
    cpu_r: Optional[StrictFloat] = Field(default=None, gt=0, description="CPU 建议分配核数")
    memory_r: Optional[StrictInt] = Field(default=None, gt=0, description="内存建议分配大小，单位 Gi")


class AdminContainerResponse(ContainerRuntimeResponse):
    """完整云端沙箱信息"""

    container_id: str = Field(description="云端沙箱 容器 ID")
    image: str = Field(description="完整镜像名称")
    user_id: str = Field(description="用户 ID")
    gitee_user: str = Field(description="码云用户名")
    gitee_repository: str = Field(description="码云仓库")
    gitee_branch: Optional[str] = Field(default=None, description="码云分支，未设置时为空")
    gitee_url: str = Field(description="码云仓库地址")
    created_at: str = Field(description="云端沙箱创建时间")
    expiration_hours: int = Field(description="云端沙箱运行时长，单位小时")
    authorize_general_account: bool = Field(description="是否授权通用码云账户登录")
    deleted_at: Optional[str] = Field(default=None, description="业务删除时间，未业务删除时为空")
    business_deleted: bool = Field(description="是否已业务删除")


class AdminCreateContainerResponse(BaseModel):
    """管理员创建云端沙箱响应"""

    container_id: str = Field(description="云端沙箱 容器 ID")
    service_id: str = Field(description="云端沙箱 服务 ID")
    image: str = Field(description="完整镜像名称")
    type: str = Field(
        default=ContainerType.TESTAGENT_CLOUD.value,
        description="云端沙箱类型：testagent_cloud / testagent_cloud_chrome / autotest_cloud",
    )
    novnc_url: Optional[str] = Field(
        default=None,
        description="Chrome/VNC 类型的 noVNC 地址；SSH-only 类型或 endpoint 不可用时为空",
    )
    status: str = Field(description="云端沙箱状态")
    endpoint: Optional[str] = Field(default=None, description="云端沙箱 SSH 访问端点")
    created_at: str = Field(description="云端沙箱创建时间")
    started_at: Optional[str] = Field(default=None, description="云端沙箱启动时间")
    expires_at: Optional[str] = Field(default=None, description="云端沙箱预计删除时间")
    cpu_usage: Optional[float] = Field(default=None, description="云端沙箱 CPU 使用率")
    memory_usage: Optional[float] = Field(default=None, description="云端沙箱内存使用率")
    auto_test_id: str | None = Field(description="自动化跑批 auto_test_id")
    source_business_id: str | None = Field(description="自动化跑批 source_business_id")
    task_type: int | None = Field(description="自动化跑批 task_type")
    user_id: str = Field(description="用户 ID")
    api_url: Optional[str] = Field(default=None, description="云端沙箱中 TestAgent 的 API 地址")
    api_token: str = Field(default="", description="云端沙箱中 TestAgent 的 API Token")
    file_share_url: str = Field(default="", description="云端沙箱产物共享链接")
    gitee_user: str = Field(description="码云用户名")
    gitee_repository: str = Field(description="码云仓库")
    gitee_branch: Optional[str] = Field(default=None, description="码云分支，未设置时为空")
    gitee_url: str = Field(description="码云仓库地址")
    expiration_hours: int = Field(description="云端沙箱运行时长，单位小时")
    authorize_general_account: bool = Field(description="是否授权通用码云账户登录")
    deleted_at: Optional[str] = Field(default=None, description="业务删除时间，未业务删除时为空")
    business_deleted: bool = Field(description="是否已业务删除")


class AdminContainerListResponse(BaseModel):
    """全部云端沙箱信息响应"""

    containers: list[AdminContainerResponse] = Field(description="全部云端沙箱完整信息")


class OrphanContainerListResponse(BaseModel):
    """孤儿云端沙箱 容器 ID 列表响应"""

    container_ids: list[str] = Field(description="云端沙箱 容器 ID 列表")


class OrphanContainerDeleteRequest(BaseModel):
    """孤儿云端沙箱批量删除请求"""

    model_config = ConfigDict(extra="forbid")

    container_ids: list[str] = Field(
        min_length=1,
        description="云端沙箱 容器 ID 列表",
    )


_POD_DELETE_SCHEMA_EXTRA: dict[str, Any] = {
    "examples": [
        {"pod_names": ["POD-ID"]}
    ]
}


class PodDeleteRequest(BaseModel):
    """按 K8s Pod 名称物理删除云端沙箱请求"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra=_POD_DELETE_SCHEMA_EXTRA,
    )

    pod_names: list[str] = Field(
        min_length=1,
        description="kubectl get pod -n <命名空间> 查出的 Pod 名称列表",
    )


class AdminStateResponse(BaseModel):
    """云端沙箱状态响应"""

    container_count: int = Field(description="活跃云端沙箱数")
    whitelist_container_count: int = Field(description="白名单用户云端沙箱数")
    admin_container_count: int = Field(description="管理员用户云端沙箱数")
    whitelist_count: int = Field(description="白名单用户数")
    admin_count: int = Field(description="管理员用户数")


class ContainerLimitRequest(BaseModel):
    """云端沙箱数量及资源限制变更请求"""

    model_config = ConfigDict(extra="forbid")

    container_limit: int = Field(ge=0, description="云端沙箱数量上限，0 表示取消数量限制")
    cpu: float = Field(gt=0, description="全部云端沙箱 CPU 最大限制，单位为核数")
    memory: int = Field(gt=0, description="全部云端沙箱内存最大限制，单位为 Gi")
    cpu_r: Optional[StrictFloat] = Field(
        default=None,
        gt=0,
        description="全部云端沙箱 CPU 建议分配数值，单位为核数",
    )
    memory_r: Optional[StrictInt] = Field(
        default=None,
        gt=0,
        description="全部云端沙箱内存建议分配数值，单位为 Gi",
    )
    delete_failed_container: StrictBool = Field(
        default=True,
        description="自动删除码云创建失败的容器",
    )


class ContainerLimitResponse(BaseModel):
    """云端沙箱数量及资源限制响应"""

    container_limit: int = Field(description="当前云端沙箱数量限制")
    cpu: float = Field(description="全部云端沙箱 CPU 最大限制，单位为核数")
    memory: int = Field(description="全部云端沙箱内存最大限制，单位为 Gi")
    cpu_r: float = Field(description="全部云端沙箱 CPU 建议分配数值，单位为核数")
    memory_r: int = Field(description="全部云端沙箱内存 建议分配数值，单位为 Gi")
    delete_failed_container: bool = Field(description="自动删除码云创建失败的容器")


class RenewSettingsRequest(BaseModel):
    """自动续期设置。"""

    model_config = ConfigDict(extra="forbid")

    renew_time: StrictInt = Field(gt=0, description="自动续期时长，单位为小时")
    renew_max: StrictInt = Field(gt=0, description="自动续期最大次数")


class RenewSettingsResponse(BaseModel):
    """自动续期设置响应。"""

    renew_time: int = Field(description="自动续期时长，单位为小时")
    renew_max: int = Field(description="自动续期最大次数")


class WaitingQueueAdminItem(BaseModel):
    """查询排队队列请求响应。"""
    user_id: str = Field(description="用户 ID")
    service_id: str = Field(description="云端沙箱服务 ID")
    processing: bool = Field(description="是否正在处理请求")


class WaitingQueueDeleteRequest(BaseModel):
    """取消排队队列响应。"""
    model_config = ConfigDict(extra="forbid")

    service_id: str = Field(min_length=1, description="云端沙箱服务 ID")
