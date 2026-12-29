"""
应用配置层：环境变量加载与校验、全局常量、settings 读写接口。

规范依据：
- v4 §5.1 环境变量（`TA_SS_*`）：必填缺失或非法值启动失败并明确报错，整数无法解析启动失败，
  `TA_SS_CONTAINER_CREATE_LIMIT_MODE` 仅允许 `user` / `repository`。
- v4 §5.2 全局常量（`Constants` 枚举）。
- v4 §4.3 / §6.2.2 settings（镜像、容器限制及功能开关）读写归属本模块；
  应用层与接口层不直接操作 settings 表。

配置在模块加载时初始化（Python 模块缓存保证整个进程仅执行一次）。
"""

from __future__ import annotations

import logging
import math
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import AsyncIterator, Literal, Optional, cast
from urllib.parse import urlsplit, urlunsplit

from domain.models import ContainerType

logger = logging.getLogger(__name__)

__all__ = [
    "ConfigError",
    "Constants",
    "MAX_CONTAINER_EXPIRATION_HOURS",
    "settings",
    "get_default_image",
    "set_default_image",
    "get_container_count_limit",
    "set_container_count_limit",
    "get_container_resource_limits",
    "get_container_resources",
    "set_container_resource_limits",
    "get_delete_failed_container",
    "set_delete_failed_container",
    "get_renew_settings",
    "set_renew_settings",
]

_ENV_PREFIX = "TA_SS_"

#: 容器最长有效时长（小时）；0 仍表示永不过期。
MAX_CONTAINER_EXPIRATION_HOURS = 365 * 24

_DEFAULT_METRICS_REFRESH_INTERVAL_SECONDS = 30

_LOG_LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR")

# 容器创建限制
CONTAINER_CREATE_LIMIT_MODES: tuple[str, ...] = ("user", "repository")
#: 容器创建限制模式
ContainerCreateLimitMode = Literal["user", "repository"]
# 沙盒服务运行模式
DeploymentEnvironment = Literal["prod", "test"]


class ConfigError(Exception):
    """配置缺失或非法，导致服务启动失败。"""
    ...


class Constants(Enum):
    """全局常量（v4 §5.2），不通过环境变量或数据库配置。"""

    #: 项目根目录
    APP_ROOT_PATH = str(Path(__file__).resolve().parent)
    #: SQLite 文件路径（v4 §6.3）
    DB_PATH = "./data/sandbox.db"
    #: 镜像上传临时文件目录
    UPLOAD_TEMP_PATH = "./temp"
    #: 允许上传的镜像文件扩展名
    UPLOAD_ALLOWED_EXTENSIONS = (".tar", ".tar.gz")
    #: 容器内 sshd 监听端口
    CONTAINER_SSH_PORT = 2222
    #: 容器内 TSCode API 监听端口
    CONTAINER_TSCODE_API_PORT = 4096
    #: 管理端分页默认每页条数（SHOULD）
    DEFAULT_PAGE_SIZE = 20
    #: 同时创建/重建 OpenSandbox 后端的进程内并发上限
    CONTAINER_CREATE_CONCURRENCY_LIMIT = 15
    #: 白名单用户默认可用的沙箱服务创建数目；0 表示无限制
    WHITELIST_USER_DEFAULT_CONTAINER_LIMIT = 3
    #: OpenSandbox 状态列表分页的最大并发数
    OPENSANDBOX_STATUS_REFRESH_CONCURRENCY = 15
    #: 系统统一时区（UTC+8）
    TIMEZONE = "Asia/Shanghai"


@dataclass(frozen=True)
class Settings:
    """加载并校验后的运行配置（v4 §5.1）。"""

    #: 实例部署模式，用于隔离卷路径和远端来源标记
    deployment_env: DeploymentEnvironment
    #: OpenSandbox 服务地址（必填）
    opensandbox_url: str
    #: OpenSandbox 认证 Key；未设置则不发送
    opensandbox_api_key: Optional[str]
    #: 容器创建限制模式：user / repository
    container_create_limit_mode: ContainerCreateLimitMode
    #: 容器默认有效时长（小时）；0 表示永不过期，正数最多 365 天
    container_default_expiration_hours: int
    #: 业务删除后的保留时长（小时）；到期后由 Scheduler 自动物理删除
    container_retention_hours: int
    #: 容器数量限制默认值（settings 表未设置时使用）；0 表示取消数量限制
    container_default_count_limit: int
    #: Registry 地址默认值
    image_default_registry: str
    #: 镜像命名空间默认值
    image_default_namespace: str
    #: Scheduler 轮询周期（秒）
    scheduler_poll_interval_seconds: int
    #: REST API 监听端口（监听地址固定 0.0.0.0）
    rest_api_port: int
    #: 容器访问本服务 REST API 的最终地址（必填，不额外处理端口）
    service_url: str
    #: REST 文档 Basic 鉴权用户名
    rest_api_username: str
    #: REST 文档 Basic 鉴权密码
    rest_api_password: str
    #: 日志级别：DEBUG / INFO / WARNING / ERROR
    log_level: str
    #: 资源指标采样周期（秒）
    metrics_refresh_interval_seconds: int = 30
    #: 容器内 PIP 包索引地址；为空时不设置，非空必须为 HTTP/HTTPS URL
    container_pip_index_url: str = ""
    #: 容器内 NPM Registry 地址；为空时不设置，非空必须为 HTTP/HTTPS URL
    container_npm_registry: str = ""
    #: 容器默认 CPU 核数；可由管理端 limit 配置覆盖
    container_default_cpu: float = 1.0
    #: 容器默认内存大小，单位 Gi；可由管理端 limit 配置覆盖
    container_default_memory: int = 1
    #: 排队队列的总大小
    waiting_queue_limit: int = 15
    #: 排队队列中各用户的有效等待数目
    waiting_queue_user_limit: int = 1
    #: FileBrowser 配置的基础地址；未配置时为 None
    filebrowser_url: Optional[str] = None
    #: FileBrowser 资源 API 地址；由基础地址规范化追加 /api
    filebrowser_api_url: Optional[str] = None
    #: FileBrowser 用户生成的 API Token；未配置时为 None
    filebrowser_api_key: Optional[str] = None
    #: FileBrowser 登录用户名；未配置时为 None
    filebrowser_username: Optional[str] = None
    #: FileBrowser 登录密码；未配置时为 None
    filebrowser_password: Optional[str] = None
    #: FileBrowser 认证模式：api_key / password；未启用时为 None
    filebrowser_auth_mode: Optional[Literal["api_key", "password"]] = None
    #: OpenSandbox 使用的预先存在的 PVC 名称
    pvc_name: Optional[str] = None
    #: FileBrowser 卷功能是否启用
    filebrowser_enabled: bool = False


def _string(name: str, default: Optional[str] = None) -> str:
    value = os.environ.get(_ENV_PREFIX + name)
    if not value:
        if default is None:
            raise ConfigError(f"缺少必填环境变量 {_ENV_PREFIX + name}")
        return default
    return value


def _string_or_none(name: str) -> Optional[str]:
    value = os.environ.get(_ENV_PREFIX + name)
    return value if value else None


def _optional_url(name: str) -> str:
    """读取可选 HTTP(S) URL；空值表示不设置对应代理。"""
    value = os.environ.get(_ENV_PREFIX + name, "")
    if value == "":
        return value
    if any(char.isspace() for char in value):
        raise ConfigError(
            f"环境变量 {_ENV_PREFIX + name} 必须为合法的 HTTP/HTTPS URL: {value!r}"
        )
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        _ = parsed.port  # 访问 port 以校验非法端口格式和范围
    except ValueError as exc:
        raise ConfigError(
            f"环境变量 {_ENV_PREFIX + name} 必须为合法的 HTTP/HTTPS URL: {value!r}"
        ) from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not hostname:
        raise ConfigError(
            f"环境变量 {_ENV_PREFIX + name} 必须为合法的 HTTP/HTTPS URL: {value!r}"
        )
    return value


def _optional_env_value(name: str, *, strip: bool = False) -> Optional[str]:
    """读取可选配置；空值及全空白值均视为未配置。"""
    value = os.environ.get(_ENV_PREFIX + name)
    if value is None or not value.strip():
        return None
    return value.strip() if strip else value


# noinspection unnecessary-cast
def _filebrowser_urls(raw_value: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """校验 FileBrowser 基础地址并生成内部资源 API 地址。"""
    if raw_value is None:
        return None, None

    value = raw_value.strip()
    if not value:
        return None, None

    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        _ = parsed.port  # 访问 port 以校验非法端口格式和范围
        has_credentials = parsed.username is not None or parsed.password is not None
    except ValueError as exc:
        raise ConfigError(
            f"环境变量 {_ENV_PREFIX}FILEBROWSER_URL 必须为不含认证信息的合法 HTTP/HTTPS URL"
        ) from exc

    if (
        any(char.isspace() for char in value)
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or parsed.scheme.lower() not in ("http", "https")
        or not parsed.netloc
        or not hostname
        or has_credentials
        or parsed.query
        or parsed.fragment
        or "?" in value
        or "#" in value
    ):
        raise ConfigError(
            f"环境变量 {_ENV_PREFIX}FILEBROWSER_URL 必须为不含认证信息的合法 HTTP/HTTPS URL"
        )

    # Keep the configured base address for the status API, while the client
    # receives a canonical URL ending in exactly one /api segment. A loopback
    # address points at the sandbox container itself, so use Docker Desktop's
    # host gateway for requests made from the container.
    scheme = cast(str, parsed.scheme).lower()
    netloc = cast(str, parsed.netloc)
    path = cast(str, parsed.path)
    base_path = path.rstrip("/")
    api_path = base_path if base_path == "/api" or base_path.endswith("/api") else (
        f"{base_path}/api" if base_path else "/api"
    )
    client_netloc = netloc
    if hostname in ("127.0.0.1", "localhost", "::1"):
        client_netloc = "host.docker.internal"
        if parsed.port is not None:
            client_netloc += f":{parsed.port}"
    api_url = urlunsplit((scheme, client_netloc, api_path, "", ""))
    return value, api_url


def _image_registry() -> str:
    value = _string("IMAGE_DEFAULT_REGISTRY")
    # noinspection HttpUrlsUsage
    for prefix in ("http://", "https://"):
        if value.startswith(prefix):
            return value[len(prefix):]
    return value


def _int(
    name: str,
    default: Optional[int] = None,
    *,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    raw = os.environ.get(_ENV_PREFIX + name)
    if raw is None or raw == "":
        if default is None:
            raise ConfigError(f"缺少必填环境变量 {_ENV_PREFIX + name}")
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            raise ConfigError(f"环境变量 {_ENV_PREFIX + name} 无法解析为整数: {raw!r}")

    if minimum is not None and value < minimum:
        raise ConfigError(
            f"环境变量 {_ENV_PREFIX + name} 必须大于等于 {minimum}: {value}"
        )
    if maximum is not None and value > maximum:
        raise ConfigError(
            f"环境变量 {_ENV_PREFIX + name} 必须小于等于 {maximum}: {value}"
        )
    return value


def _float(
    name: str,
    default: Optional[float] = None,
    *,
    minimum: Optional[float] = None,
    maximum: Optional[float] = None,
) -> float:
    raw = os.environ.get(_ENV_PREFIX + name)
    if raw is None or raw == "":
        if default is None:
            raise ConfigError(f"缺少必填环境变量 {_ENV_PREFIX + name}")
        value = default
    else:
        try:
            value = float(raw)
        except ValueError:
            raise ConfigError(f"环境变量 {_ENV_PREFIX + name} 无法解析为数字: {raw!r}")

    if not math.isfinite(value):
        raise ConfigError(f"环境变量 {_ENV_PREFIX + name} 必须为有限数字: {value!r}")
    if minimum is not None and value < minimum:
        raise ConfigError(
            f"环境变量 {_ENV_PREFIX + name} 必须大于等于 {minimum}: {value}"
        )
    if maximum is not None and value > maximum:
        raise ConfigError(
            f"环境变量 {_ENV_PREFIX + name} 必须小于等于 {maximum}: {value}"
        )
    return value


_deployment_env = cast(DeploymentEnvironment, _string("DEPLOYMENT_ENV"))
if _deployment_env not in ("prod", "test"):
    raise ConfigError(
        f"环境变量 {_ENV_PREFIX}DEPLOYMENT_ENV 仅允许 prod / test，当前值: {_deployment_env!r}"
    )

_create_limit_mode = cast(ContainerCreateLimitMode, _string("CONTAINER_CREATE_LIMIT_MODE"))
if _create_limit_mode not in CONTAINER_CREATE_LIMIT_MODES:
    raise ConfigError(
        f"环境变量 {_ENV_PREFIX}CONTAINER_CREATE_LIMIT_MODE 仅允许 "
        f"{' / '.join(CONTAINER_CREATE_LIMIT_MODES)}，当前值: {_create_limit_mode!r}"
    )

_log_level = _string("LOG_LEVEL", "INFO")
if _log_level not in _LOG_LEVELS:
    raise ConfigError(
        f"环境变量 {_ENV_PREFIX}LOG_LEVEL 仅允许 {' / '.join(_LOG_LEVELS)}，当前值: {_log_level!r}"
    )

_filebrowser_url, _filebrowser_api_url = _filebrowser_urls(
    _optional_env_value("FILEBROWSER_URL", strip=True)
)
_filebrowser_api_key = _optional_env_value("FILEBROWSER_API_KEY")
_filebrowser_username = _optional_env_value("FILEBROWSER_USERNAME")
_filebrowser_password = _optional_env_value("FILEBROWSER_PASSWORD")
_pvc_name = _optional_env_value("PVC_NAME", strip=True)
_filebrowser_auth_mode: Optional[Literal["api_key", "password"]] = None
_filebrowser_enabled = False
if (_filebrowser_username is None) != (_filebrowser_password is None):
    raise ConfigError(
        "FileBrowser 用户名和密码必须同时配置"
    )
if _filebrowser_url is None:
    # URL 为空时，其他 FileBrowser 配置不单独启用卷功能；保留配置值供
    # 诊断/状态模型使用，但客户端不会被创建。
    if (
        _filebrowser_api_key is not None
        or _filebrowser_username is not None
        or _filebrowser_password is not None
    ):
        logger.warning("FileBrowser 卷功能未启用：缺少 TA_SS_FILEBROWSER_URL")
else:
    if _pvc_name is None:
        raise ConfigError(
            "FileBrowser 卷功能已配置，但缺少必填环境变量 TA_SS_PVC_NAME"
        )
    if _filebrowser_username is not None and _filebrowser_password is not None:
        _filebrowser_auth_mode = "password"
    elif _filebrowser_api_key is not None:
        _filebrowser_auth_mode = "api_key"
    else:
        raise ConfigError(
            "FileBrowser 必须配置 API KEY 或完整的用户名密码认证"
        )
    _filebrowser_enabled = True

settings: Settings = Settings(
    deployment_env=_deployment_env,
    opensandbox_url=_string("OPENSANDBOX_URL"),
    opensandbox_api_key=_string_or_none("OPENSANDBOX_API_KEY"),
    container_create_limit_mode=_create_limit_mode,
    container_retention_hours=_int("CONTAINER_RETENTION_HOURS", default=24 * 7, minimum=0),
    container_default_expiration_hours=_int(
        "CONTAINER_DEFAULT_EXPIRATION_HOURS",
        default=24,
        minimum=0,
        maximum=MAX_CONTAINER_EXPIRATION_HOURS,
    ),
    container_default_count_limit=_int("CONTAINER_DEFAULT_COUNT_LIMIT", default=0, minimum=0),
    image_default_registry=_image_registry(),
    image_default_namespace=_string("IMAGE_DEFAULT_NAMESPACE", "testagent"),
    rest_api_username=_string("REST_API_USERNAME"),
    rest_api_password=_string("REST_API_PASSWORD"),
    scheduler_poll_interval_seconds=_int("SCHEDULER_POLL_INTERVAL_SECONDS", 5, minimum=1),
    metrics_refresh_interval_seconds=_int(
        "METRICS_REFRESH_INTERVAL_SECONDS",
        _DEFAULT_METRICS_REFRESH_INTERVAL_SECONDS,
        minimum=1,
    ),
    rest_api_port=_int("REST_API_PORT", 8080, minimum=1, maximum=65535),
    service_url=_string("SERVICE_URL"),
    log_level=_log_level,
    container_pip_index_url=_optional_url("PROXY_PIP_INDEX_URL"),
    container_npm_registry=_optional_url("PROXY_NPM_REGISTRY"),
    container_default_cpu=_float("CONTAINER_DEFAULT_CPU", 1.0, minimum=0.01),
    container_default_memory=_int("CONTAINER_DEFAULT_MEMORY", 1, minimum=1),
    waiting_queue_limit=_int("WAITING_QUEUE_LIMIT", 15, minimum=1),
    waiting_queue_user_limit=_int("WAITING_QUEUE_USER_LIMIT", 1, minimum=1),
    filebrowser_url=_filebrowser_url,
    filebrowser_api_url=_filebrowser_api_url if _filebrowser_enabled else None,
    filebrowser_api_key=_filebrowser_api_key,
    filebrowser_username=_filebrowser_username,
    filebrowser_password=_filebrowser_password,
    filebrowser_auth_mode=_filebrowser_auth_mode,
    pvc_name=_pvc_name,
    filebrowser_enabled=_filebrowser_enabled,
)


# ---------------------------------------------------------------------------
# settings 读写（v4 §4.3 / §6.2.2）：默认镜像、容器限制及功能开关
# 应用层与接口层通过本模块访问，不直接操作 settings 表。
# ---------------------------------------------------------------------------

SETTINGS_KEY_DEFAULT_IMAGE_TESTAGENT_CLOUD = "default_image_testagent_cloud"
SETTINGS_KEY_DEFAULT_IMAGE_AUTOTEST_CLOUD = "default_image_autotest_cloud"
SETTINGS_KEY_CONTAINER_COUNT_LIMIT = "container_count_limit"
SETTINGS_KEY_CONTAINER_CPU_LIMIT = "container_cpu_limit"
SETTINGS_KEY_CONTAINER_MEMORY_LIMIT = "container_memory_limit"
SETTINGS_KEY_CONTAINER_CPU_REQUEST = "container_cpu_request"
SETTINGS_KEY_CONTAINER_MEMORY_REQUEST = "container_memory_request"
SETTINGS_KEY_DELETE_FAILED_CONTAINER = "delete_failed_container"
SETTINGS_KEY_RENEW_TIME = "renew_time"
SETTINGS_KEY_RENEW_MAX = "renew_max"

_DEFAULT_IMAGE_SETTINGS_KEYS: dict[str, str] = {
    ContainerType.TESTAGENT_CLOUD.value: SETTINGS_KEY_DEFAULT_IMAGE_TESTAGENT_CLOUD,
    ContainerType.TESTAGENT_CLOUD_CHROME.value: SETTINGS_KEY_DEFAULT_IMAGE_TESTAGENT_CLOUD,
    ContainerType.AUTOTEST_CLOUD.value: SETTINGS_KEY_DEFAULT_IMAGE_AUTOTEST_CLOUD,
}


def _default_image_settings_key(container_type: ContainerType) -> str:
    """按容器类型返回默认镜像在 settings 表中的 key。"""
    return _DEFAULT_IMAGE_SETTINGS_KEYS[container_type.value]


@asynccontextmanager
async def _settings_scope() -> AsyncIterator:
    from infra.db import session_scope
    from infra.repositories import SettingsRepository

    async with session_scope() as session:
        yield SettingsRepository(session)


async def get_default_image(
    container_type: ContainerType = ContainerType.TESTAGENT_CLOUD,
) -> Optional[str]:
    """读取指定容器类型的默认镜像完整引用；未设置返回 None。

    `container_type` 缺省为 `testagent_cloud`，TestAgent Chrome 类型共用同一默认镜像组。
    """
    async with _settings_scope() as repo:
        row = await repo.get(_default_image_settings_key(container_type))
    return row.value if row is not None else None


async def set_default_image(
    value: Optional[str],
    container_type: ContainerType = ContainerType.TESTAGENT_CLOUD,
) -> None:
    """设置指定容器类型的默认镜像完整引用；传 None 表示取消默认。"""
    key = _default_image_settings_key(container_type)
    async with _settings_scope() as repo:
        if value is None:
            await repo.delete(key)
        else:
            await repo.set(key, value)


async def get_container_count_limit() -> int:
    """读取容器数量限制；数据库未设置时返回 `TA_SS_CONTAINER_DEFAULT_COUNT_LIMIT`。"""
    async with _settings_scope() as repo:
        row = await repo.get(SETTINGS_KEY_CONTAINER_COUNT_LIMIT)
    if row is None:
        return settings.container_default_count_limit
    try:
        return int(row.value)
    except ValueError:
        raise ConfigError(f"数据库中的容器数量限制非法: {row.value!r}")


async def set_container_count_limit(value: int) -> None:
    """设置容器数量限制。"""
    async with _settings_scope() as repo:
        await repo.set(SETTINGS_KEY_CONTAINER_COUNT_LIMIT, str(int(value)))


async def get_container_resources() -> tuple[float, int, float, int]:
    """读取容器 CPU/内存 limit 与 request；旧设置缺 request 时回退到 limit。"""
    async with _settings_scope() as repo:
        cpu_row = await repo.get(SETTINGS_KEY_CONTAINER_CPU_LIMIT)
        memory_row = await repo.get(SETTINGS_KEY_CONTAINER_MEMORY_LIMIT)
        cpu_request_row = await repo.get(SETTINGS_KEY_CONTAINER_CPU_REQUEST)
        memory_request_row = await repo.get(SETTINGS_KEY_CONTAINER_MEMORY_REQUEST)

    if cpu_row is None:
        cpu = settings.container_default_cpu
    else:
        try:
            cpu = float(cpu_row.value)
        except ValueError:
            raise ConfigError(f"数据库中的容器 CPU 最大限制非法: {cpu_row.value!r}")
        if not math.isfinite(cpu) or cpu <= 0:
            raise ConfigError(f"数据库中的容器 CPU 最大限制非法: {cpu_row.value!r}")

    if memory_row is None:
        memory = settings.container_default_memory
    else:
        try:
            memory = int(memory_row.value)
        except ValueError:
            raise ConfigError(f"数据库中的容器内存最大限制非法: {memory_row.value!r}")
        if memory <= 0:
            raise ConfigError(f"数据库中的容器内存最大限制非法: {memory_row.value!r}")

    if cpu_request_row is None:
        cpu_request = cpu
    else:
        try:
            cpu_request = float(cpu_request_row.value)
        except ValueError:
            raise ConfigError(
                f"数据库中的容器 CPU 建议分配限制非法: {cpu_request_row.value!r}"
            )
        if not math.isfinite(cpu_request) or cpu_request <= 0:
            raise ConfigError(
                f"数据库中的容器 CPU 建议分配限制非法: {cpu_request_row.value!r}"
            )

    if memory_request_row is None:
        memory_request = memory
    else:
        try:
            memory_request = int(memory_request_row.value)
        except ValueError:
            raise ConfigError(
                f"数据库中的容器内存建议分配限制非法: {memory_request_row.value!r}"
            )
        if memory_request <= 0:
            raise ConfigError(
                f"数据库中的容器内存建议分配限制非法: {memory_request_row.value!r}"
            )

    if cpu_request > cpu:
        raise ConfigError("数据库中的容器 CPU 建议分配数值不得大于最大限制数值")
    if memory_request > memory:
        raise ConfigError("数据库中的容器内存建议分配数值不得大于最大限制数值")

    return cpu, memory, cpu_request, memory_request


async def get_container_resource_limits() -> tuple[float, int]:
    """读取容器 CPU/内存 limit；数据库未设置时返回环境变量默认值。"""
    cpu, memory, _, _ = await get_container_resources()
    return cpu, memory


async def set_container_resource_limits(
    cpu: float,
    memory: int,
    *,
    cpu_r: Optional[float] = None,
    memory_r: Optional[int] = None,
) -> None:
    """在一个事务中设置 CPU/内存 limit 和 request。"""
    if (
        isinstance(cpu, bool)
        or not isinstance(cpu, (int, float))
        or not math.isfinite(cpu)
        or cpu <= 0
    ):
        raise ConfigError("容器 CPU 最大限制必须为正数")
    if isinstance(memory, bool) or not isinstance(memory, int) or memory <= 0:
        raise ConfigError("容器内存最大限制必须为正整数")
    if cpu_r is None:
        cpu_r = cpu
    if memory_r is None:
        memory_r = memory
    if (
        isinstance(cpu_r, bool)
        or not isinstance(cpu_r, (int, float))
        or not math.isfinite(cpu_r)
        or cpu_r <= 0
        or cpu_r > cpu
    ):
        raise ConfigError("容器 CPU 建议分配数值必须为正数且不得大于最大限制数值")
    if (
        isinstance(memory_r, bool)
        or not isinstance(memory_r, int)
        or memory_r <= 0
        or memory_r > memory
    ):
        raise ConfigError("容器内存 建议分配数值必须为正整数且不得大于最大限制数值")
    async with _settings_scope() as repo:
        await repo.set(SETTINGS_KEY_CONTAINER_CPU_LIMIT, format(cpu, "g"))
        await repo.set(SETTINGS_KEY_CONTAINER_MEMORY_LIMIT, str(memory))
        await repo.set(SETTINGS_KEY_CONTAINER_CPU_REQUEST, format(cpu_r, "g"))
        await repo.set(SETTINGS_KEY_CONTAINER_MEMORY_REQUEST, str(memory_r))


async def get_delete_failed_container() -> bool:
    """读取失败容器自动删除开关；未配置时默认开启。"""
    async with _settings_scope() as repo:
        row = await repo.get(SETTINGS_KEY_DELETE_FAILED_CONTAINER)
    if row is None:
        return True
    value = row.value.strip().lower()
    if value == "true":
        return True
    if value == "false":
        return False
    raise ConfigError(f"数据库中的失败容器自动删除配置非法: {row.value!r}")


async def set_delete_failed_container(value: bool) -> None:
    """持久化失败容器自动删除开关。"""
    if not isinstance(value, bool):
        raise ConfigError("失败容器自动删除配置必须为布尔值")
    async with _settings_scope() as repo:
        await repo.set(SETTINGS_KEY_DELETE_FAILED_CONTAINER, str(value).lower())


async def get_renew_settings() -> tuple[int, int]:
    """读取自动续期时长和最大续期次数；未配置时默认返回 24/3。"""
    async with _settings_scope() as repo:
        renew_time_row = await repo.get(SETTINGS_KEY_RENEW_TIME)
        renew_max_row = await repo.get(SETTINGS_KEY_RENEW_MAX)

    renew_time = _positive_setting_value(renew_time_row, SETTINGS_KEY_RENEW_TIME, 24)
    renew_max = _positive_setting_value(renew_max_row, SETTINGS_KEY_RENEW_MAX, 3)
    return renew_time, renew_max


async def set_renew_settings(renew_time: int, renew_max: int) -> tuple[int, int]:
    """在同一事务中持久化自动续期的两项设置。"""
    if isinstance(renew_time, bool) or not isinstance(renew_time, int) or renew_time <= 0:
        raise ConfigError("renew_time 必须为正整数")
    if isinstance(renew_max, bool) or not isinstance(renew_max, int) or renew_max <= 0:
        raise ConfigError("renew_max 必须为正整数")

    async with _settings_scope() as repo:
        await repo.set(SETTINGS_KEY_RENEW_TIME, str(renew_time))
        await repo.set(SETTINGS_KEY_RENEW_MAX, str(renew_max))
    return renew_time, renew_max


def _positive_setting_value(row: object, key: str, default: int) -> int:
    if row is None:
        return default
    value = getattr(row, "value", None)
    if not isinstance(value, str):
        raise ConfigError(f"数据库中的 {key} 配置非法: {value!r}")
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigError(f"数据库中的 {key} 配置非法: {value!r}") from exc
    if parsed <= 0 or str(parsed) != value:
        raise ConfigError(f"数据库中的 {key} 配置非法: {value!r}")
    return parsed
