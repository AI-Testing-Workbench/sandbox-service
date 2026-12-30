"""
容器管理应用层（v4 §11、§14.5~§14.9）。

- 后端业务逻辑集中于此：创建（含创建限制原子校验）、操作（Start/Stop/Restart）、
  业务删除、恢复、立即删除、状态查询与剩余时间、日志查询、设置业务有效时长、业务条件查询、
  孤儿容器查询与清理。
- REST 接口仅承担必要输入/输出，不重复业务判断。
- 运行时状态来自 OpenSandbox（不落库）；业务数据写入 SQLite。
- 创建限制使用用户级互斥、进程内配额预留和短 SQLite 事务（v4 §11.2、§6.3；单实例部署）。
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    NoReturn,
    Optional,
    TypeVar,
    cast,
)
from urllib.parse import quote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from application.blacklist import ensure_user_not_blacklisted
from application import image as image_service
from application.container_source import resolve_container_source
from application.git_api import report_git_status
from application.gitee_validation import (
    normalise_git_branch,
    normalise_gitee_name,
    normalise_gitee_url,
)
from application.runtime_cache import (
    ENDPOINT_TTL_SECONDS,
    STATUS_TTL_SECONDS,
    CachedRuntimeStatus,
    runtime_cache,
)
from application.waiting_queue import waiting_queue
from application.volume_copy import (
    copy_service_volumes_best_effort,
    restore_volume_directories_best_effort,
)
from application.volume_paths import (
    build_sandbox_volumes,
    build_volume_path_plan,
)
from application.volume_storage import (
    PreparedVolumeDirectories,
    prepare_volume_directories,
    rollback_volume_directories,
)
from config import Constants, MAX_CONTAINER_EXPIRATION_HOURS, settings
from config import get_container_count_limit as _cfg_count_limit
from config import get_default_image as _cfg_default_image
from config import get_container_resources as _cfg_resources
from config import set_container_count_limit as _cfg_set_count_limit
from config import set_container_resource_limits as _cfg_set_resource_limits
from config import get_delete_failed_container as _cfg_get_delete_failed_container
from config import set_delete_failed_container as _cfg_set_delete_failed_container
from config import get_renew_settings as _cfg_get_renew_settings
from config import set_renew_settings as _cfg_set_renew_settings
from domain.errors import (
    BusinessConflictError,
    ContainerNotFoundError,
    DefaultImageNotConfiguredError,
    ExternalDependencyError,
    InvalidArgumentError,
    LimitReachedError,
    VolumePathConflictError,
)
from domain.models import (
    ContainerStatus,
    ContainerType,
    GitStatus,
    add_hours_to_iso,
    get_public_git_fin_status,
    map_runtime_state,
    resolve_container_status,
)
from infra.db import session_scope
from infra.opensandbox.client import (
    OpenSandboxError,
    SandboxFailedError,
    SandboxNotFoundError,
    normalize_log_text,
)
from infra.opensandbox.types import (
    SandboxEndpoint,
    SandboxMetrics,
    SandboxRuntimeSnapshot,
    SandboxStatus,
    SandboxVolume,
)
from infra.filebrowser import (
    FileBrowserClient,
    FileBrowserConflictError,
    FileBrowserNotFoundError,
)
from infra.orm import Container as ContainerRow
from infra.repositories import (
    AdminUserRepository,
    ContainerRepository,
    WhitelistUserRepository,
)
from application.git_sessions import get_git_session_store

if TYPE_CHECKING:
    from infra.opensandbox.client import OpenSandboxClient

logger = logging.getLogger(__name__)

__all__ = [
    "CreateContainerParams",
    "CreatedContainer",
    "ContainerStatusView",
    "UserContainerFilesView",
    "ExpirationView",
    "RenewalCandidate",
    "AdminContainerView",
    "ContainerLimitView",
    "AdminStateView",
    "NOVNC_PORT",
    "build_novnc_url",
    "get_status",
    "fetch_runtime_snapshot",
    "get_container_logs",
    "create_container",
    "validate_create_container",
    "enqueue_waiting_container",
    "create_params_to_queue_payload",
    "create_params_from_queue_payload",
    "has_global_creation_capacity",
    "replace_container",
    "get_opensandbox_client",
    "get_filebrowser_client",
    "close_cached_clients",
    "lifecycle_guard",
    "cleanup_volume_for_container",
    "mark_missing_container_business_deleted",
    "start",
    "stop",
    "restart",
    "business_delete",
    "business_delete_if_expired",
    "business_delete_failed_container",
    "restore",
    "permanent_delete",
    "set_expiration",
    "get_renew_settings",
    "set_renew_settings",
    "get_expired_renewal_candidate",
    "auto_renew_expired_container",
    "map_container_id",
    "query_container_ids",
    "list_user_container_files",
    "list_orphan_container_ids",
    "delete_orphan_containers",
    "delete_sandboxes_by_pod_names",
    "list_admin_containers",
    "get_admin_container",
    "get_container_limit",
    "set_container_limit",
]

_TZ = ZoneInfo(Constants.TIMEZONE.value)
_CleanupResult = TypeVar("_CleanupResult")


async def _await_shielded_cleanup(
    awaitable: Awaitable[_CleanupResult],
) -> _CleanupResult:
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # noinspection broad-exception
        try:
            await asyncio.shield(task)
        except BaseException:
            pass
        raise

#: Lifecycle policy updates are coordinated separately and never held across remote I/O.
_lifecycle_policy_lock = asyncio.Lock()
_creation_reservation_lock = asyncio.Lock()
_creation_reservations: dict[str, _CreationReservationEntry] = {}
_backend_creation_capacity = asyncio.Semaphore(
    Constants.CONTAINER_CREATE_CONCURRENCY_LIMIT.value
)
_SOURCE_METADATA_KEY = "testagent-cloud"
_TEST_SOURCE_METADATA_KEY = "testagent-cloud-test"
_SOURCE_METADATA_VALUE = "true"
_CONTAINER_TYPE_METADATA_KEY = "container-type"
_TESTAGENT_CLOUD_TYPE_METADATA_KEY = "testagent-cloud-type"
_CONTAINER_START_WAIT_TIMEOUT_SECONDS = 120.0
_CONTAINER_START_POLL_INTERVAL_SECONDS = 1.0
#: 镜像内 noVNC/websockify 监听端口（tscode-server 镜像内固定 6080）
NOVNC_PORT = 6080


@dataclass
class _KeyedLockEntry:
    lock: asyncio.Lock
    references: int = 0


class _KeyedLockPool:
    """Event-loop-local keyed locks reclaimed after holders and waiters leave."""

    def __init__(self) -> None:
        self._entries: dict[str, _KeyedLockEntry] = {}

    @asynccontextmanager
    async def hold(self, key: str) -> AsyncIterator[None]:
        entry = self._entries.get(key)
        if entry is None:
            entry = _KeyedLockEntry(asyncio.Lock())
            self._entries[key] = entry
        entry.references += 1

        acquired = False
        try:
            await entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            entry.references -= 1
            if entry.references == 0 and self._entries.get(key) is entry:
                self._entries.pop(key, None)


_service_lifecycle_locks = _KeyedLockPool()
_user_volume_locks = _KeyedLockPool()
_user_creation_locks = _KeyedLockPool()


@dataclass
class _CreationReservationEntry:
    user_id: str
    pending_container_id: Optional[str] = None


@dataclass
class _CreationQuotaReservation:
    reservation_id: Optional[str]
    handed_off: bool = False
    uncertain: bool = False

    def mark_uncertain_locked(self, container_id: str) -> None:
        if self.reservation_id is None:
            return
        entry = _creation_reservations.get(self.reservation_id)
        if entry is not None:
            entry.pending_container_id = container_id
            self.uncertain = True

    def handoff_locked(self) -> None:
        if self.reservation_id is not None:
            _creation_reservations.pop(self.reservation_id, None)
        self.handed_off = True

    async def release(self) -> None:
        if self.handed_off or self.uncertain or self.reservation_id is None:
            return
        async with _creation_reservation_lock:
            _creation_reservations.pop(self.reservation_id, None)
        self.handed_off = True

    async def resolve_uncertain(self) -> None:
        if not self.uncertain or self.reservation_id is None:
            return
        async with _creation_reservation_lock:
            _creation_reservations.pop(self.reservation_id, None)
        self.uncertain = False
        self.handed_off = True


class _CreateOrphanGate:
    """Allow concurrent creates while giving waiting orphan operations priority."""

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._active_creators = 0
        self._orphan_active = False
        self._orphan_waiters = 0

    @asynccontextmanager
    async def creation(self) -> AsyncIterator[None]:
        async with self._condition:
            await self._condition.wait_for(
                lambda: not self._orphan_active and self._orphan_waiters == 0
            )
            self._active_creators += 1
        try:
            yield
        finally:
            await _await_shielded_cleanup(self._leave_creation())

    async def _leave_creation(self) -> None:
        async with self._condition:
            self._active_creators -= 1
            self._condition.notify_all()

    @asynccontextmanager
    async def orphan_operation(self) -> AsyncIterator[None]:
        acquired = False
        async with self._condition:
            self._orphan_waiters += 1
            try:
                await self._condition.wait_for(
                    lambda: self._active_creators == 0 and not self._orphan_active
                )
                self._orphan_active = True
                acquired = True
            finally:
                self._orphan_waiters -= 1
                self._condition.notify_all()
        try:
            yield
        finally:
            if acquired:
                await _await_shielded_cleanup(self._leave_orphan_operation())

    async def _leave_orphan_operation(self) -> None:
        async with self._condition:
            self._orphan_active = False
            self._condition.notify_all()


_create_orphan_gate = _CreateOrphanGate()


@asynccontextmanager
async def _user_directory_guard(*user_ids: str) -> AsyncIterator[None]:
    async with AsyncExitStack() as stack:
        for user_id in sorted({value for value in user_ids if value}):
            await stack.enter_async_context(_user_volume_locks.hold(user_id))
        yield


_VolumeOperationResult = TypeVar("_VolumeOperationResult")


async def _run_volume_io(
    user_ids: tuple[str, ...],
    operation: Callable[..., _VolumeOperationResult],
    *args: Any,
    **kwargs: Any,
) -> _VolumeOperationResult:
    """Run FileBrowser work under user locks and retain them until worker exit."""
    async with _user_directory_guard(*user_ids):
        call = partial(operation, *args, **kwargs)
        worker = asyncio.create_task(asyncio.to_thread(call))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            while not worker.done():
                # noinspection broad-exception
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled():
                worker.exception()
            raise


def _instance_source_metadata() -> dict[str, str]:
    key = (
        _TEST_SOURCE_METADATA_KEY
        if settings.deployment_env == "test"
        else _SOURCE_METADATA_KEY
    )
    return {key: _SOURCE_METADATA_VALUE}


# noinspection HttpUrlsUsage
def build_novnc_url(endpoint: Optional[str]) -> Optional[str]:
    """由容器内 noVNC(6080) 的 endpoint 构造简洁的浏览器访问地址。

    `endpoint` 是 OpenSandbox 对容器内 6080 端口的解析结果：
    - K8s 直连：`<pod-ip>:6080` → 生成 `http://<pod-ip>:6080/vnc.html`
    - docker 直连：`host:port/proxy/6080` → 生成 `http://host:port/proxy/6080/vnc.html`
    - K8s 网关路由：`host/sandboxes/<id>/6080`（或带签名路径）→ 原路径下追加 `/vnc.html`

    host/port 直接从 6080 endpoint 解析（不再经 SSH/2222 或 /proxy 转发推导），
    不带任何查询参数。仅支持 Chrome/VNC 的容器类型使用。
    """
    if not endpoint:
        return None
    candidate = endpoint.strip()
    if not candidate:
        return None
    scheme = "http"
    lowered = candidate.lower()
    if lowered.startswith("https://"):
        scheme = "https"
        candidate = candidate[len("https://"):]
    elif lowered.startswith("http://"):
        candidate = candidate[len("http://"):]
    parsed = urlsplit(f"{scheme}://{candidate}")
    hostname = parsed.hostname
    if not hostname:
        return None
    port = parsed.port or (443 if scheme == "https" else 80)
    page_path = parsed.path.rstrip("/") + "/vnc.html"
    return urlunsplit((scheme, f"{hostname}:{port}", page_path, "", ""))


def _build_file_share_url(file_share_key: str) -> str:
    """按数据库 key 和当前代理基础地址动态构造分享 URL，不持久化完整地址。"""
    base_url = settings.filebrowser_url
    if not file_share_key or not base_url:
        return ""
    parsed = urlsplit(base_url)
    base_path = parsed.path.rstrip("/")
    if base_path.endswith("/api"):
        base_path = base_path[:-4]
    share_path = f"{base_path}/public/share/{quote(file_share_key, safe='')}"
    return urlunsplit((parsed.scheme, parsed.netloc, share_path, "", ""))


async def _novnc_url(container_id: str, container_type_value: str) -> Optional[str]:
    """Chrome/VNC 类型查询 6080 endpoint 生成 noVNC 地址；其余返回 None。

    读取 6080 失败时返回 None（不影响 SSH/状态查询）。
    """
    try:
        supports_chrome_vnc = ContainerType(container_type_value).supports_chrome_vnc
    except ValueError:
        return None
    if not supports_chrome_vnc:
        return None
    # noinspection broad-exception
    try:
        ep = await get_opensandbox_client().get_endpoint(container_id, NOVNC_PORT)
    except Exception:
        return None
    endpoint = getattr(ep, "endpoint", None)
    if not endpoint:
        return None
    return build_novnc_url(endpoint)


async def fetch_runtime_snapshot(
    container_id: str,
    container_type_value: str,
    *,
    include_metrics: bool = False,
    include_endpoints: bool = True,
    status_override: Optional[SandboxStatus] = None,
) -> SandboxRuntimeSnapshot:
    """通过单次适配器快照获取状态及运行时字段。"""
    client = get_opensandbox_client()
    try:
        supports_chrome_vnc = ContainerType(container_type_value).supports_chrome_vnc
    except ValueError:
        supports_chrome_vnc = False
    endpoint_ports = [Constants.CONTAINER_SSH_PORT.value] if include_endpoints else []
    if supports_chrome_vnc and include_endpoints:
        endpoint_ports.append(NOVNC_PORT)
    running_only_endpoint_ports = (
        [Constants.CONTAINER_TSCODE_API_PORT.value] if include_endpoints else []
    )

    get_snapshot = getattr(client, "get_runtime_snapshot", None)
    if callable(get_snapshot):
        get_snapshot_call = cast(
            Callable[..., Awaitable[SandboxRuntimeSnapshot]],
            get_snapshot,
        )
        return await get_snapshot_call(
            container_id,
            tuple(endpoint_ports),
            tuple(running_only_endpoint_ports),
            include_metrics=include_metrics,
            include_endpoints=include_endpoints,
            status_override=status_override,
        )

    status = status_override or await client.get_status(container_id)
    endpoints: dict[int, SandboxEndpoint] = {}
    endpoint_errors: dict[int, Exception] = {}
    ports = list(endpoint_ports)
    if map_runtime_state(status.state) is ContainerStatus.RUNNING:
        ports.extend(
            port for port in running_only_endpoint_ports if port not in ports
        )
    get_endpoint = getattr(client, "get_endpoint", None)
    if callable(get_endpoint):
        get_endpoint_call = cast(
            Callable[[str, int], Awaitable[SandboxEndpoint]],
            get_endpoint,
        )
        for port in ports:
            try:
                endpoints[port] = await get_endpoint_call(container_id, port)
            except Exception as exc:  # noqa: BLE001 Preserve per-endpoint semantics.
                endpoint_errors[port] = exc

    metrics: Optional[SandboxMetrics] = None
    get_metrics = getattr(client, "get_metrics", None)
    if (
        include_metrics
        and map_runtime_state(status.state) is ContainerStatus.RUNNING
        and callable(get_metrics)
    ):
        get_metrics_call = cast(
            Callable[[str], Awaitable[Optional[SandboxMetrics]]],
            get_metrics,
        )
        # noinspection broad-exception
        try:
            metrics = await get_metrics_call(container_id)
        except SandboxNotFoundError:
            raise
        except Exception:  # noqa: BLE001 Metrics are optional runtime data.
            metrics = None
    return SandboxRuntimeSnapshot(
        status=status,
        endpoints=endpoints,
        endpoint_errors=endpoint_errors,
        metrics=metrics if isinstance(metrics, SandboxMetrics) else None,
    )


async def list_runtime_statuses() -> tuple[dict[str, SandboxStatus], float]:
    """Share a short-lived, instance-filtered status list between API and Scheduler."""
    scope = str(settings.deployment_env)
    cached = runtime_cache.get_status_list(scope)
    if cached is not None:
        return cached
    if runtime_cache.retry_after("", "status-list") > 0:
        raise ExternalDependencyError("运行状态暂不可用，请稍后重试")

    generation = runtime_cache.status_list_generation()

    async def fetch() -> tuple[dict[str, SandboxStatus], float]:
        if runtime_cache.retry_after("", "status-list") > 0:
            raise ExternalDependencyError("运行状态暂不可用，请稍后重试")
        try:
            statuses = await get_opensandbox_client().list_container_statuses(
                metadata=_instance_source_metadata(),
                semaphore=runtime_cache.status_refresh_semaphore(),
            )
        except Exception:
            runtime_cache.record_failure("", "status-list")
            raise
        sampled_at = time.monotonic()
        runtime_cache.record_success("", "status-list")
        runtime_cache.store_status_list(scope, statuses, generation, sampled_at)
        return statuses, sampled_at

    return await runtime_cache.run_singleflight(
        (scope, "", "status-list", generation),
        fetch,
    )


async def get_status_for_list_omission(
    container_id: str, batch_sampled_at: float, expected_version: int
) -> tuple[SandboxStatus, float]:
    """Confirm an omitted item with one bounded, batch-scoped status refresh."""
    scope = str(settings.deployment_env)
    if runtime_cache.version(container_id) != expected_version:
        raise ExternalDependencyError("容器生命周期已变更，请重试")
    cached = runtime_cache.get_status_list_fallback(
        scope, batch_sampled_at, container_id, expected_version
    )
    if cached is not None:
        return cached
    if runtime_cache.retry_after(container_id, "status-omission") > 0:
        raise ExternalDependencyError("运行状态暂不可用，请稍后重试")
    generation = int(batch_sampled_at * 1_000_000)

    async def fetch() -> tuple[SandboxStatus, float]:
        if runtime_cache.retry_after(container_id, "status-omission") > 0:
            raise ExternalDependencyError("运行状态暂不可用，请稍后重试")
        try:
            async with runtime_cache.status_refresh_semaphore():
                snapshot = await get_opensandbox_client().get_runtime_snapshot(
                    container_id, (), include_endpoints=False
                )
                status = snapshot.status
        except SandboxNotFoundError:
            raise
        except Exception:
            if runtime_cache.version(container_id) == expected_version:
                runtime_cache.record_failure(container_id, "status-omission")
            raise
        sampled_at = time.monotonic()
        if runtime_cache.version(container_id) != expected_version:
            raise ExternalDependencyError("容器生命周期已变更，请重试")
        runtime_cache.record_success(container_id, "status-omission")
        runtime_cache.store_status_list_fallback(
            scope, batch_sampled_at, container_id, expected_version, status, sampled_at
        )
        return status, sampled_at

    return await runtime_cache.run_singleflight(
        (scope, container_id, f"status-omission:{generation}", expected_version), fetch
    )


async def fetch_coalesced_runtime_snapshot(
    service_id: str,
    container_id: str,
    container_type_value: str,
    *,
    status_override: SandboxStatus,
    include_endpoints: bool,
    expected_version: int,
) -> SandboxRuntimeSnapshot:
    """Share endpoint refreshes for the same active service backend."""
    if not include_endpoints:
        return SandboxRuntimeSnapshot(status=status_override)

    async def fetch() -> SandboxRuntimeSnapshot:
        async with runtime_cache.status_refresh_semaphore():
            return await fetch_runtime_snapshot(
                container_id,
                container_type_value,
                include_endpoints=True,
                status_override=status_override,
            )

    return await runtime_cache.run_singleflight(
        (service_id, container_id, "endpoint", expected_version),
        fetch,
    )


@asynccontextmanager
async def lifecycle_guard(service_id: str) -> AsyncIterator[None]:
    """Serialize conflicting operations for one stable service identity."""
    async with _service_lifecycle_locks.hold(service_id):
        yield


async def mark_missing_container_business_deleted(
    container_id: str,
    *,
    expected_version: Optional[int] = None,
    expected_service_id: Optional[str] = None,
) -> bool:
    """将意外缺失的活跃远端容器标记为业务删除并保留记录和卷。"""
    async with session_scope() as session:
        candidate = await ContainerRepository(session).get(container_id)
    if candidate is None:
        return False
    service_id = candidate.service_id
    if expected_service_id is not None and service_id != expected_service_id:
        return False
    async with lifecycle_guard(service_id):
        if expected_version is not None and runtime_cache.version(container_id) != expected_version:
            return False
        async with session_scope() as session:
            repo = ContainerRepository(session)
            row = await repo.get(container_id)
            if (
                row is None
                or row.service_id != service_id
                or row.deleted_at is not None
                or row.stop_at is not None
                or (expected_service_id is not None and row.service_id != expected_service_id)
                or (expected_version is not None and runtime_cache.version(container_id) != expected_version)
            ):
                return False
            await repo.business_delete(container_id, _now_iso())
            # The missing backend already satisfies the persisted delete intent.
            await repo.clear_stop_intent(container_id)
    get_git_session_store().suspend_session(service_id)
    from scheduler.lifecycle import discard_container_status

    discard_container_status(container_id)
    logger.info("远端容器意外缺失，已标记为业务删除: %s", container_id)
    return True


async def cleanup_volume_for_container(
    user_id: str,
    service_id: str,
    file_share_key: str = "",
) -> None:
    """在线程池执行同步 FileBrowser 清理，避免阻塞 asyncio 事件循环。"""
    await _run_volume_io(
        (user_id,),
        _cleanup_volume_for_container_sync,
        user_id,
        service_id,
        file_share_key,
    )


def _cleanup_volume_for_container_sync(
    user_id: str,
    service_id: str,
    file_share_key: str = "",
) -> None:
    """尽力清理物理删除容器对应的 FileBrowser service/用户目录。

    分享撤销和卷目录清理失败均不阻断调用方删除数据库记录；只有确认 service
    目录删除成功后才会检查并删除空的用户父目录。
    """
    if not settings.filebrowser_enabled:
        return
    try:
        client = get_filebrowser_client()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "初始化 FileBrowser 清理失败: %s",
            type(exc).__name__,
        )
        return

    if file_share_key:
        try:
            client.delete_share(file_share_key)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "FileBrowser 分享撤销失败: service_id=%s, %s",
                service_id,
                type(exc).__name__,
            )

    try:
        plan = build_volume_path_plan(user_id, service_id)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "初始化 FileBrowser 卷清理失败: %s",
            type(exc).__name__,
        )
        return

    try:
        try:
            service_deleted = client.delete_resource(plan.service_path)
        except FileBrowserNotFoundError:
            service_deleted = True
        if not service_deleted:
            logger.error("FileBrowser service 目录删除未成功: %s", plan.service_path)
            return
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "FileBrowser service 目录清理失败: path=%s, %s",
            plan.service_path,
            type(exc).__name__,
        )
        return

    try:
        try:
            items = client.list_directory(plan.user_path)
        except FileBrowserNotFoundError:
            return
        if not items.is_empty:
            return
        try:
            user_deleted = client.delete_resource(plan.user_path)
        except FileBrowserNotFoundError:
            user_deleted = True
        if not user_deleted:
            logger.error("FileBrowser 空用户目录删除未成功: %s", plan.user_path)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "FileBrowser 用户目录清理失败: path=%s, %s",
            plan.user_path,
            type(exc).__name__,
        )


def _create_file_share_for_directory(
    client: FileBrowserClient,
    path: str,
) -> str:
    """Only create a share when the target is an existing directory."""
    try:
        resource = client.get_resource(path)
    except FileBrowserNotFoundError:
        return ""
    if not resource.is_directory:
        return ""
    return client.create_share(path).hash


@dataclass(frozen=True)
class CreateContainerParams:
    user_id: str
    source_service_id: str = ""
    skip_git: bool = False
    enable_testagent_auto_start: bool = True
    explicit_fields: frozenset[str] = frozenset()
    image: Optional[str] = None
    gitee_user: Optional[str] = None
    gitee_repository: Optional[str] = None
    gitee_branch: Optional[str] = None
    gitee_url: Optional[str] = ""
    authorize_general_account: Optional[bool] = None
    expiration_hours: Optional[int] = None
    #: CPU 最大限制核数，无单位，例如 0.5 / 1
    cpu: Optional[float] = None
    #: 内存最大限制大小，单位固定 Gi，例如 1 / 2
    memory: Optional[int] = None
    #: CPU 建议分配核数，无单位，例如 0.5 / 1
    cpu_r: Optional[float] = None
    #: 内存建议分配大小，单位固定 Gi，例如 1 / 2
    memory_r: Optional[int] = None
    #: 容器具体运行类型，省略时使用仅 SSH 的 testagent_cloud。
    container_type: ContainerType = ContainerType.TESTAGENT_CLOUD
    auto_test_id: Optional[str] = None
    source_business_id: Optional[str] = None
    task_type: Optional[int] = None
    from_param_admin_flag: bool = False


@dataclass(frozen=True)
class CreatedContainer:
    container_id: str
    image: str
    container_type: ContainerType
    expiration_hours: int
    authorize_general_account: bool
    created_at: str
    status: ContainerStatus
    service_id: str


@dataclass(frozen=True)
class _ContainerReplacementPlan:
    previous_container_id: str
    container_type: str
    image: str
    expiration_hours: int
    expiration_hours_update: Optional[int]
    created_at: str
    authorize_general_account: bool
    enable_testagent_auto_start: bool
    resource_limits: dict[str, str]
    resource_requests: dict[str, str]


@dataclass(frozen=True)
class _PreparedCreate:
    params: CreateContainerParams
    source_user_id: str
    resource_limits: dict[str, str]
    resource_requests: dict[str, str]
    gitee_url: str
    gitee_user: str
    gitee_repository: str
    expiration_hours: int
    image: str


@dataclass(frozen=True)
class ContainerStatusView:
    container_id: str
    service_id: str
    status: ContainerStatus
    renew_count: int = 0
    container_type: str = ContainerType.TESTAGENT_CLOUD.value
    endpoint: Optional[str] = None
    started_at: Optional[str] = None
    expires_at: Optional[str] = None
    cpu_usage: Optional[float] = None
    memory_usage: Optional[float] = None
    gitee_user: str = ""
    gitee_repository: str = ""
    gitee_url: str = ""
    gitee_branch: Optional[str] = None
    api_url: Optional[str] = None
    api_token: str = ""
    novnc_url: Optional[str] = None
    git_fin_status: str = "pending"
    auto_test_id: Optional[str] = None
    source_business_id: Optional[str] = None
    task_type: Optional[int] = None
    file_share_url: str = ""


@dataclass(frozen=True)
class UserContainerFilesView:
    """User-safe file service summary projected from the administrator view."""

    service_id: str
    container_type: str
    status: str
    git_fin_status: str
    expires_at: Optional[str]
    file_share_url: str
    gitee_user: str
    gitee_repository: str
    gitee_url: str
    gitee_branch: Optional[str]


@dataclass(frozen=True)
class ExpirationView:
    container_id: str
    service_id: str
    expires_at: Optional[str]


@dataclass(frozen=True)
class RenewalCandidate:
    """上游查询后用于校验自动续期条件的容器快照。"""

    service_id: str
    container_id: str
    created_at: str
    expiration_hours: int
    renew_count: int
    user_id: str = ""
    gitee_url: str = ""
    gitee_user: str = ""
    gitee_repository: str = ""


@dataclass(frozen=True)
class AdminContainerView:
    """管理端容器完整视图，合并持久化业务字段和运行时字段。"""

    container_id: str
    service_id: str
    image: str
    user_id: str
    gitee_user: str
    gitee_repository: str
    gitee_branch: Optional[str]
    gitee_url: str
    api_token: str
    created_at: str
    expiration_hours: int
    renew_count: int
    authorize_general_account: bool
    status: ContainerStatus
    endpoint: Optional[str]
    api_url: Optional[str]
    started_at: Optional[str]
    expires_at: Optional[str]
    cpu_usage: Optional[float]
    memory_usage: Optional[float]
    deleted_at: Optional[str]
    business_deleted: bool
    container_type: str = ContainerType.TESTAGENT_CLOUD.value
    novnc_url: Optional[str] = None
    git_fin_status: str = "pending"
    auto_test_id: Optional[str] = None
    source_business_id: Optional[str] = None
    task_type: Optional[int] = None
    file_share_url: str = ""


@dataclass(frozen=True)
class ContainerLimitView:
    """管理端容器数量及资源限制视图。"""

    container_limit: int
    cpu: float
    memory: int
    cpu_r: float
    memory_r: int
    delete_failed_container: bool


@dataclass(frozen=True)
class AdminStateView:
    """管理员首页基础统计视图。"""

    container_count: int
    whitelist_container_count: int
    admin_container_count: int
    whitelist_count: int
    admin_count: int


# ---------------------------------------------------------------------------
# 客户端惰性单例（供测试注入）
# ---------------------------------------------------------------------------
_opensandbox_client: Optional[OpenSandboxClient] = None
_filebrowser_client: Optional[FileBrowserClient] = None


def get_opensandbox_client() -> OpenSandboxClient:
    """获取（惰性创建的）OpenSandbox 客户端；供业务与 Scheduler 复用，测试可注入替身。"""
    global _opensandbox_client
    client = _opensandbox_client
    if client is None:
        from infra.opensandbox.client import OpenSandboxClient

        client = OpenSandboxClient()
        _opensandbox_client = client
    return client


def get_filebrowser_client() -> FileBrowserClient:
    """获取惰性 FileBrowser 客户端；卷功能关闭时禁止调用。"""
    global _filebrowser_client
    if not settings.filebrowser_enabled:
        raise ExternalDependencyError("FileBrowser 卷功能未启用")
    client = _filebrowser_client
    if client is None:
        client = FileBrowserClient()
        _filebrowser_client = client
    return client


def close_cached_clients() -> None:
    """Drop lazy clients after their individual requests and sandboxes are closed."""
    global _opensandbox_client, _filebrowser_client
    _opensandbox_client = None
    _filebrowser_client = None


def _now() -> datetime:
    return datetime.now(_TZ)


def _now_iso() -> str:
    return _now().isoformat()


def _validate_expiration_hours(expiration_hours: int) -> None:
    if not 0 <= expiration_hours <= MAX_CONTAINER_EXPIRATION_HOURS:
        raise InvalidArgumentError(
            "expiration_hours 必须在 0 到 "
            f"{MAX_CONTAINER_EXPIRATION_HOURS} 之间"
        )


def _creation_expiration_hours(created_at: str, expiration_hours: int) -> tuple[int, bool]:
    """返回最终有效时长及是否已执行周末顺延。"""
    if expiration_hours <= 0:
        return expiration_hours, False

    created = datetime.fromisoformat(created_at)
    if created.tzinfo is None:
        created = created.replace(tzinfo=_TZ)
    else:
        created = created.astimezone(_TZ)
    expires = created + timedelta(hours=expiration_hours)
    if expires.weekday() == 5:
        grace_hours = 48
    elif expires.weekday() == 6:
        grace_hours = 24
    else:
        return expiration_hours, False
    if expiration_hours + grace_hours > MAX_CONTAINER_EXPIRATION_HOURS:
        return expiration_hours, False
    return expiration_hours + grace_hours, True


# ---------------------------------------------------------------------------
# 容器创建（T6.1 + T6.2）
# ---------------------------------------------------------------------------


class _RetryableSandboxCreateError(Exception):
    """Internal signal used only for failed OpenSandbox create API calls."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


# noinspection broad-exception
async def create_container(
    params: CreateContainerParams,
    *,
    service_id: Optional[str] = None,
) -> CreatedContainer:
    """创建容器；后端创建失败时按既有上限重试。"""
    for attempt in range(3):
        try:
            return await _create_container_once(params, service_id=service_id)
        except _RetryableSandboxCreateError as failure:
            if attempt == 2:
                logger.warning("OpenSandbox 创建失败，已耗尽 3 次尝试: user_id=%s", params.user_id)
                _raise_backend_service_error("创建容器", failure.cause)
            logger.warning(
                "OpenSandbox 创建失败，将进行第 %s 次重试: user_id=%s",
                attempt + 1,
                params.user_id,
            )
            await asyncio.sleep(2.0 + random.uniform(0.0, 0.25))
    raise AssertionError("unreachable")


async def validate_create_container(params: CreateContainerParams) -> None:
    """使用真实创建流程相同的无副作用预检校验参数。"""
    await _prepare_create(params)


async def enqueue_waiting_container(
    params: CreateContainerParams,
    service_id: str,
) -> None:
    """复用创建参数校验，并在目标用户创建锁内原子入队。"""
    await validate_create_container(params)
    async with _user_creation_locks.hold(params.user_id):
        waiting_queue.enqueue(
            params.user_id,
            service_id,
            create_params_to_queue_payload(params),
            tuple(sorted(params.explicit_fields)),
        )


def create_params_to_queue_payload(params: CreateContainerParams) -> dict[str, Any]:
    """将类型化创建参数转换为可写入快照的 JSON 数据。"""
    from dataclasses import asdict

    payload = asdict(params)
    payload["explicit_fields"] = sorted(params.explicit_fields)
    payload["container_type"] = params.container_type.value
    return payload


def create_params_from_queue_payload(
    payload: dict[str, Any],
    explicit_fields: tuple[str, ...],
) -> CreateContainerParams:
    """从队列快照项还原类型化创建参数。"""
    values = dict(payload)
    values.pop("explicit_fields", None)
    values["container_type"] = ContainerType(values["container_type"])
    values["explicit_fields"] = frozenset(explicit_fields)
    return CreateContainerParams(**values)


async def has_global_creation_capacity() -> bool:
    """按普通全局配额口径检查余量，不为队列预留配额。"""
    limit = await _cfg_count_limit()
    if limit <= 0:
        return True
    async with _creation_reservation_lock:
        async with session_scope() as session:
            repo = ContainerRepository(session)
            for reservation_id, entry in tuple(_creation_reservations.items()):
                if entry.pending_container_id is not None:
                    await repo.get(entry.pending_container_id)
                    _creation_reservations.pop(reservation_id, None)
            active = await repo.count_active_quota_containers()
            return active + len(_creation_reservations) < limit


async def _prepare_create(params: CreateContainerParams) -> _PreparedCreate:
    """解析来源并校验创建参数，不预留配额或修改状态。"""
    _validate_required(params, validate_gitee=not params.source_service_id)
    source_user_id = params.user_id
    if params.source_service_id:
        source = await resolve_container_source(
            params.source_service_id,
            user_id=params.user_id,
            gitee_user=params.gitee_user,
            gitee_repository=params.gitee_repository,
            gitee_branch=params.gitee_branch,
            gitee_url=params.gitee_url,
            authorize_general_account=params.authorize_general_account,
            expiration_hours=params.expiration_hours,
            auto_test_id=params.auto_test_id,
            source_business_id=params.source_business_id,
            task_type=params.task_type,
            container_type=params.container_type,
            explicit_fields=params.explicit_fields,
            _from_param_admin_flag=params.from_param_admin_flag,
        )
        source_user_id = source.source_user_id
        params = replace(
            params,
            gitee_user=source.gitee_user,
            gitee_repository=source.gitee_repository,
            gitee_branch=source.gitee_branch,
            gitee_url=source.gitee_url,
            authorize_general_account=source.authorize_general_account,
            expiration_hours=source.expiration_hours,
            auto_test_id=source.auto_test_id,
            source_business_id=source.source_business_id,
            task_type=source.task_type,
            container_type=source.container_type,
        )
        _validate_required(params)
    else:
        # 来源创建沿用历史绑定，只有新输入需要做格式校验和规范化。
        params = replace(
            params,
            gitee_url=normalise_gitee_url(params.gitee_url),
            gitee_user=normalise_gitee_name(params.gitee_user, repository=False),
            gitee_repository=normalise_gitee_name(params.gitee_repository, repository=True),
            gitee_branch=normalise_git_branch(params.gitee_branch),
        )
    _validate_autotest_fields(params)
    resource_limits, resource_requests = await _resource_settings(params)
    gitee_url = _normalise_optional_gitee_value(params.gitee_url)
    gitee_user = _normalise_optional_gitee_value(params.gitee_user)
    gitee_repository = _normalise_optional_gitee_value(params.gitee_repository)
    expiration_hours = (
        params.expiration_hours
        if params.expiration_hours is not None
        else settings.container_default_expiration_hours
    )
    _validate_expiration_hours(expiration_hours)
    image = await _resolve_image(params)
    if not await image_service.check_image_pushed(image):
        if not params.image:
            raise DefaultImageNotConfiguredError("默认镜像未推送")
        raise InvalidArgumentError("镜像尚未推送")
    return _PreparedCreate(
        params=params,
        source_user_id=source_user_id,
        resource_limits=resource_limits,
        resource_requests=resource_requests,
        gitee_url=gitee_url,
        gitee_user=gitee_user,
        gitee_repository=gitee_repository,
        expiration_hours=expiration_hours,
        image=image,
    )


async def _create_container_once(
    params: CreateContainerParams,
    *,
    service_id: Optional[str] = None,
) -> CreatedContainer:
    """创建并自动启动容器（v4 §11.1）。

    - 镜像：`params.image` 为空则使用**该容器类型**的默认镜像；默认镜像未配置抛 400 语义错误。
    - 创建限制（模式 / 数量）在此校验，白名单用户跳过全部；并发通过进程互斥 + SQLite 单写者保证。
    - 容器名：随机字符串（仅表示容器本身，不承载业务信息）；SSH 端口固定 2222；
      环境变量注入 `TESTAGENT_CLOUD_SERVICE_USER` /
      `TESTAGENT_CLOUD_SERVICE_ID` / `TESTAGENT_CLOUD_SERVICE_URL` /
      `TESTAGENT_CLOUD_TYPE` /
      `TESTAGENT_CLOUD_GITEE_USER` / `TESTAGENT_CLOUD_GITEE_REPOSITORY` /
      `TESTAGENT_CLOUD_GITEE_BRANCH`（为空也注入空值）
      及 `TESTAGENT_CLOUD_AUTHORIZE_GENERAL_ACCOUNT`（true/false），并注入
      `PIP_INDEX_URL` / `NPM_CONFIG_REGISTRY` 代理源；CPU / 内存可选覆盖默认资源限制。
      OpenSandbox metadata 额外注入当前实例的来源标记与
      `container-type=<type>`、`testagent-cloud-type=<type>`（类型识别）。
    - 类型：`testagent_cloud` 只起 SSH；
      `testagent_cloud_chrome` 与 `autotest_cloud` 额外注入
      `TESTAGENT_ENABLE_CHROME=1` 并提供 noVNC endpoint。TestAgent 两种类型共用默认镜像。
    """
    prepared = await _prepare_create(params)
    params = prepared.params
    source_user_id = prepared.source_user_id
    resource_limits = prepared.resource_limits
    resource_requests = prepared.resource_requests
    gitee_url = prepared.gitee_url
    gitee_user = prepared.gitee_user
    gitee_repository = prepared.gitee_repository
    expiration_hours = prepared.expiration_hours
    image = prepared.image
    async with _creation_admission(
        params.user_id,
        gitee_user,
        gitee_repository,
        params.container_type,
    ) as quota_reservation:

        git_session = get_git_session_store().create_session(
            params.user_id,
            service_id=service_id,
            wait_for_container=True,
            skip_git=params.skip_git,
        )
        service_id = git_session.service_id
        if service_id is None:
            raise ExternalDependencyError("创建 Git 初始化会话失败")

        volume_client: Optional[FileBrowserClient] = None
        prepared_volume_directories: Optional[PreparedVolumeDirectories] = None
        volumes: Optional[list[SandboxVolume]] = None
        app_share_path: Optional[str] = None
        if settings.filebrowser_enabled:
            try:
                volume_plan = build_volume_path_plan(params.user_id, service_id)
                app_share_path = next(
                    (
                        mount.filebrowser_path
                        for mount in volume_plan.mount_paths
                        if mount.mount_path == "/app"
                    ),
                    None,
                )
                volume_client = get_filebrowser_client()
                assert volume_client is not None
                prepared_volume_directories = await _run_volume_io(
                    (params.user_id,),
                    prepare_volume_directories,
                    volume_client,
                    volume_plan,
                    create_mount_directories=not bool(params.source_service_id),
                )
                volumes = build_sandbox_volumes(volume_plan, settings.pvc_name or "")
                if params.source_service_id:
                    try:
                        source_plan = build_volume_path_plan(
                            source_user_id,
                            params.source_service_id,
                        )
                        await _run_volume_io(
                            (source_user_id, params.user_id),
                            copy_service_volumes_best_effort,
                            volume_client,
                            source_plan,
                            volume_plan,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "FileBrowser 来源卷路径处理失败，继续创建: source=%s, target=%s, error=%s",
                            params.source_service_id,
                            service_id,
                            type(exc).__name__,
                        )
                        await _run_volume_io(
                            (params.user_id,),
                            restore_volume_directories_best_effort,
                            volume_client,
                            volume_plan,
                        )
            except asyncio.CancelledError:
                await _run_volume_io(
                    (params.user_id,),
                    rollback_volume_directories,
                    volume_client,
                    prepared_volume_directories,
                )
                get_git_session_store().discard_session(service_id)
                raise
            except Exception as exc:  # noqa: BLE001
                await _run_volume_io(
                    (params.user_id,),
                    rollback_volume_directories,
                    volume_client,
                    prepared_volume_directories,
                )
                get_git_session_store().discard_session(service_id)
                _raise_volume_creation_error("准备卷目录", exc)

        container_type_value = params.container_type.value
        container_name = uuid.uuid4().hex[:12]
        try:
            opensandbox_client = get_opensandbox_client()
            create_kwargs = _sandbox_create_kwargs(
                name=container_name,
                service_id=service_id,
                user_id=params.user_id,
                container_type=container_type_value,
                gitee_user=gitee_user,
                gitee_repository=gitee_repository,
                gitee_branch=params.gitee_branch,
                gitee_url=gitee_url,
                authorize_general_account=params.authorize_general_account is True,
                resource_limits=resource_limits,
                resource_requests=resource_requests,
                volumes=volumes,
                enable_testagent_auto_start=params.enable_testagent_auto_start,
                skip_git=params.skip_git,
            )
        except Exception as exc:
            try:
                await _run_volume_io(
                    (params.user_id,),
                    rollback_volume_directories,
                    volume_client,
                    prepared_volume_directories,
                )
            finally:
                get_git_session_store().discard_session(service_id)
            _raise_backend_service_error("创建容器", exc)

        (
            container_id,
            created_at,
            expiration_hours,
            weekend_extended,
        ) = await _create_and_register_container(
            client=opensandbox_client,
            image=image,
            name=container_name,
            create_kwargs=create_kwargs,
            service_id=service_id,
            params=params,
            container_type=container_type_value,
            gitee_url=gitee_url,
            gitee_user=gitee_user,
            gitee_repository=gitee_repository,
            expiration_hours=expiration_hours,
            prepared_volume_directories=prepared_volume_directories,
            volume_client=volume_client,
            quota_reservation=quota_reservation,
        )

        # The create/orphan gate was released after the durable ID registration;
        # user serialization and the shared creation slot remain held to RUNNING.
        try:
            await _wait_for_container_running(opensandbox_client, container_id)
            get_git_session_store().mark_container_running(service_id)
            await opensandbox_client.wait_for_ssh(container_id)
        except asyncio.CancelledError:
            await _cleanup_created_container(
                container_id,
                service_id,
                prepared_volume_directories,
                volume_client,
            )
            async with session_scope() as session:
                await ContainerRepository(session).delete(container_id)
            raise
        except Exception as exc:  # noqa: BLE001
            await _cleanup_created_container(
                container_id,
                service_id,
                prepared_volume_directories,
                volume_client,
            )
            # noinspection broad-exception
            try:
                async with session_scope() as session:
                    await ContainerRepository(session).delete(container_id)
            except Exception:  # noqa: BLE001
                logger.exception("容器未能启动且数据库记录清理失败: %s", container_id)
            _raise_backend_service_error("等待容器运行或 SSH 就绪", exc)

        if params.skip_git:
            try:
                await report_git_status(
                    service_id,
                    params.user_id,
                    GitStatus.INITIALIZED,
                )
            except asyncio.CancelledError:
                await _cleanup_created_container(
                    container_id,
                    service_id,
                    prepared_volume_directories,
                    volume_client,
                )
                async with session_scope() as session:
                    await ContainerRepository(session).delete(container_id)
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("提交 Git 初始化最终状态失败: %s", type(exc).__name__)
                await _cleanup_created_container(
                    container_id,
                    service_id,
                    prepared_volume_directories,
                    volume_client,
                )
                # noinspection broad-exception
                try:
                    async with session_scope() as session:
                        await ContainerRepository(session).delete(container_id)
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "Git 最终状态提交失败且数据库记录清理失败: %s",
                        container_id,
                    )
                raise ExternalDependencyError("提交 Git 初始化最终状态失败") from exc

        if volume_client is not None and app_share_path is not None:
            try:
                file_share_key = await _run_volume_io(
                    (params.user_id,),
                    _create_file_share_for_directory,
                    volume_client,
                    app_share_path,
                )
                if file_share_key:
                    async with session_scope() as session:
                        saved = await ContainerRepository(session).update_file_share_key(
                            service_id,
                            file_share_key,
                        )
                    if not saved:
                        logger.warning(
                            "FileBrowser 分享 key 未能写入容器记录: service_id=%s",
                            service_id,
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "FileBrowser 分享创建失败，继续创建容器且不保存 key: service_id=%s, error=%s",
                    service_id,
                    type(exc).__name__,
                )

        if weekend_extended:
            from infra.zh_robot import notify

            notify(
                params.user_id,
                "沙箱续期通知",
                "当前沙箱将在周末期间过期，已被自动延期至周一",
                style=1,
            )

        return CreatedContainer(
            container_id=container_id,
            image=image,
            container_type=params.container_type,
            expiration_hours=expiration_hours,
            authorize_general_account=params.authorize_general_account is True,
            created_at=created_at,
            status=ContainerStatus.PENDING,
            service_id=service_id,
        )


async def replace_container(
    service_id: str,
    params: CreateContainerParams,
) -> CreatedContainer:
    """替换已完成 Git 初始化的服务后端，同时保持服务身份与数据卷。"""
    if params.source_service_id:
        raise InvalidArgumentError("不能同时使用 from 与 replace 字段")

    async with lifecycle_guard(service_id):
        plan = await _prepare_container_replacement(service_id, params)
        async with _backend_creation_admission(params.user_id):
            client = get_opensandbox_client()
            await _persist_stop_intent(service_id, plan.previous_container_id)

            from scheduler.lifecycle import (
                mark_container_start_requested,
                mark_container_stop_requested,
                mark_container_stopped,
            )

            mark_container_stop_requested(plan.previous_container_id)
            try:
                await client.delete(plan.previous_container_id)
            except SandboxNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001
                mark_container_stopped(plan.previous_container_id)
                _raise_backend_service_error("替换容器", exc)

            try:
                new_container_id = await _rebuild_backend(
                    service_id,
                    replacement=plan,
                    _creation_admitted=True,
                )
            except Exception:
                mark_container_stopped(plan.previous_container_id)
                raise

            mark_container_start_requested(new_container_id)
            return CreatedContainer(
                container_id=new_container_id,
                image=plan.image,
                container_type=ContainerType(plan.container_type),
                expiration_hours=(
                    plan.expiration_hours_update
                    if plan.expiration_hours_update is not None
                    else plan.expiration_hours
                ),
                authorize_general_account=plan.authorize_general_account,
                created_at=plan.created_at,
                status=ContainerStatus.RUNNING,
                service_id=service_id,
            )


async def _prepare_container_replacement(
    service_id: str,
    params: CreateContainerParams,
) -> _ContainerReplacementPlan:
    """在写入 Stop 意图前解析并校验全部替换参数。"""
    if not params.user_id or not params.user_id.strip():
        raise InvalidArgumentError("user_id 不能为空")
    ensure_user_not_blacklisted(params.user_id)
    _validate_resource_overrides(params)

    async with session_scope() as session:
        row = await ContainerRepository(session).get_by_service_id(service_id)
        if row is None:
            raise ContainerNotFoundError("云端沙箱不存在")
        if row.deleted_at is not None:
            raise BusinessConflictError("不能替换业务删除的云端沙箱")
        if row.git_fin_status != "initialized":
            raise BusinessConflictError("不能替换码云初始化未成功的云端沙箱")
        if row.user_id != params.user_id:
            raise BusinessConflictError("请求用户与目标云端沙箱用户不一致")

        try:
            container_type = ContainerType(row.container_type)
        except ValueError:
            raise BusinessConflictError("目标云端沙箱类型无效") from None

        resolved_type_params = replace(params, container_type=container_type)
        _validate_autotest_fields(resolved_type_params)

        explicit = params.explicit_fields
        if "type" in explicit and params.container_type is not container_type:
            raise BusinessConflictError("请求的云端沙箱类型与目标不一致")

        fixed_string_fields = (
            ("gitee_user", params.gitee_user, row.gitee_user),
            ("gitee_repository", params.gitee_repository, row.gitee_repository),
            ("gitee_url", params.gitee_url, row.gitee_url),
            ("gitee_branch", params.gitee_branch, row.gitee_branch),
        )
        for field_name, requested, persisted in fixed_string_fields:
            if field_name not in explicit:
                continue
            requested_value = _normalise_optional_gitee_value(requested)
            persisted_value = _normalise_optional_gitee_value(persisted)
            if requested_value != persisted_value:
                raise BusinessConflictError("请求的码云配置与目标云端沙箱不一致")

        task_string_fields = (
            ("auto_test_id", params.auto_test_id, row.auto_test_id),
            ("source_business_id", params.source_business_id, row.source_business_id),
        )
        for field_name, requested, persisted in task_string_fields:
            if field_name not in explicit or (
                requested is not None and not requested.strip()
            ):
                continue
            if requested != persisted:
                raise BusinessConflictError("Autotest 任务字段与目标云端沙箱不一致")
        if (
            "task_type" in explicit
            and params.task_type is not None
            and params.task_type != row.task_type
        ):
            raise BusinessConflictError("Autotest 任务字段与目标云端沙箱不一致")

        authorize_general_account = bool(row.authorize_general_account)
        if (
            "authorize_general_account" in explicit
            and params.authorize_general_account is not authorize_general_account
        ):
            raise BusinessConflictError("请求的码云配置与目标云端沙箱不一致")

        previous_container_id = row.container_id
        user_id = row.user_id
        container_type_value = row.container_type
        gitee_user = row.gitee_user
        gitee_repository = row.gitee_repository
        gitee_branch = row.gitee_branch
        gitee_url = row.gitee_url
        expiration_hours = row.expiration_hours
        created_at = row.created_at

    expiration_hours_update = (
        params.expiration_hours
        if "expiration_hours" in params.explicit_fields
        and params.expiration_hours is not None
        else None
    )
    if expiration_hours_update is not None:
        _validate_expiration_hours(expiration_hours_update)
    resolved_expiration_hours = (
        expiration_hours_update
        if expiration_hours_update is not None
        else expiration_hours
    )
    resolved_params = replace(
        params,
        user_id=user_id,
        source_service_id="",
        container_type=container_type,
        gitee_user=gitee_user,
        gitee_repository=gitee_repository,
        gitee_branch=gitee_branch,
        gitee_url=gitee_url,
        authorize_general_account=authorize_general_account,
        expiration_hours=resolved_expiration_hours,
    )
    image = await _resolve_image(resolved_params)
    if not await image_service.check_image_pushed(image):
        raise ExternalDependencyError("目标镜像尚未推送")
    resource_limits, resource_requests = await _resource_settings(resolved_params)
    return _ContainerReplacementPlan(
        previous_container_id=previous_container_id,
        container_type=container_type_value,
        image=image,
        expiration_hours=expiration_hours,
        expiration_hours_update=expiration_hours_update,
        created_at=created_at,
        authorize_general_account=authorize_general_account,
        enable_testagent_auto_start=params.enable_testagent_auto_start,
        resource_limits=resource_limits,
        resource_requests=resource_requests,
    )


def _sandbox_create_kwargs(
    *,
    name: str,
    service_id: str,
    user_id: str,
    container_type: str,
    gitee_user: str,
    gitee_repository: str,
    gitee_branch: Optional[str],
    gitee_url: str,
    authorize_general_account: bool,
    resource_limits: dict[str, str],
    volumes: Optional[list[SandboxVolume]],
    resource_requests: Optional[dict[str, str]] = None,
    enable_testagent_auto_start: bool = True,
    skip_git: bool = False,
) -> dict[str, Any]:
    """Build common OpenSandbox metadata, environment, resources, and volumes."""
    env = {
        "TESTAGENT_CLOUD_MODE": "1",
        "TESTAGENT_CLOUD_TYPE": container_type,
        "TESTAGENT_CLOUD_SERVICE_USER": user_id,
        "TESTAGENT_CLOUD_SERVICE_ID": service_id,
        "TESTAGENT_CLOUD_SERVICE_URL": settings.service_url,
        "TESTAGENT_AUTO_START": "1" if enable_testagent_auto_start else "0",
        "TESTAGENT_CLOUD_SKIP_GIT": "1" if skip_git else "0",
        "TESTAGENT_CLOUD_GITEE_USER": gitee_user,
        "TESTAGENT_CLOUD_GITEE_REPOSITORY": gitee_repository,
        "TESTAGENT_CLOUD_GITEE_BRANCH": gitee_branch or "",
        "TESTAGENT_CLOUD_GITEE_URL": gitee_url,
        "TESTAGENT_CLOUD_AUTHORIZE_GENERAL_ACCOUNT": (
            "true" if authorize_general_account else "false"
        ),
        "TESTAGENT_CLOUD_PIP_URL": settings.container_pip_index_url,
        "TESTAGENT_CLOUD_NPM_URL": settings.container_npm_registry,
    }
    if ContainerType(container_type).supports_chrome_vnc:
        env["TESTAGENT_ENABLE_CHROME"] = "1"
    create_kwargs: dict[str, Any] = {
        "name": name,
        "env": env,
        "metadata": {
            "name": name,
            **_instance_source_metadata(),
            _CONTAINER_TYPE_METADATA_KEY: container_type,
            _TESTAGENT_CLOUD_TYPE_METADATA_KEY: container_type,
        },
        "resource_limits": resource_limits,
    }
    if resource_requests is not None:
        create_kwargs["resource_requests"] = resource_requests
    if volumes is not None:
        create_kwargs["volumes"] = volumes
    return create_kwargs


async def _wait_for_container_running(
    client: "OpenSandboxClient",
    container_id: str,
) -> None:
    """轮询 OpenSandbox，直到新容器真实进入 RUNNING。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CONTAINER_START_WAIT_TIMEOUT_SECONDS
    terminal_states = {"FAILED", "PAUSED", "EXITED", "STOPPED", "TERMINATED", "DEAD"}
    while True:
        status = await client.get_status(container_id)
        state = (status.state or "").strip().upper()
        if state == "RUNNING":
            return
        if state in terminal_states:
            raise RuntimeError(f"容器未能启动，OpenSandbox 状态为 {state}")
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError("等待容器进入 RUNNING 状态超时")
        await asyncio.sleep(min(_CONTAINER_START_POLL_INTERVAL_SECONDS, remaining))


async def _cleanup_created_container(
    container_id: str,
    service_id: str,
    prepared_volume_directories: Optional[PreparedVolumeDirectories] = None,
    volume_client: Optional[FileBrowserClient] = None,
) -> None:
    """回收已创建的远端容器、卷目录和 Git 内存会话。"""
    # noinspection broad-exception
    try:
        # 数据库写入失败或会话绑定失败时尽力回收远端容器，避免留下孤儿资源。
        await get_opensandbox_client().delete(container_id)
    except Exception:  # noqa: BLE001
        logger.exception("创建后回收远端容器失败: %s", container_id)
    finally:
        try:
            if prepared_volume_directories is not None and volume_client is not None:
                await _run_volume_io(
                    (prepared_volume_directories.plan.user_id,),
                    rollback_volume_directories,
                    volume_client,
                    prepared_volume_directories,
                )
        finally:
            get_git_session_store().discard_session(service_id)


async def _create_and_register_container(
    *,
    client: "OpenSandboxClient",
    image: str,
    name: str,
    create_kwargs: dict[str, Any],
    service_id: str,
    params: CreateContainerParams,
    container_type: str,
    gitee_url: str,
    gitee_user: str,
    gitee_repository: str,
    expiration_hours: int,
    prepared_volume_directories: Optional[PreparedVolumeDirectories],
    volume_client: Optional[FileBrowserClient],
    quota_reservation: _CreationQuotaReservation,
) -> tuple[str, str, int, bool]:
    """Create and durably register one new backend before leaving orphan protection."""
    async with _create_orphan_gate.creation():
        try:
            created = await client.create(image, **create_kwargs)
        except asyncio.CancelledError:
            try:
                await _cleanup_failed_remote_create(name)
            finally:
                try:
                    if prepared_volume_directories is not None and volume_client is not None:
                        await _run_volume_io(
                            (params.user_id,),
                            rollback_volume_directories,
                            volume_client,
                            prepared_volume_directories,
                        )
                finally:
                    get_git_session_store().discard_session(service_id)
            raise
        except Exception as exc:
            try:
                await _cleanup_failed_remote_create(name)
            finally:
                try:
                    await _run_volume_io(
                        (params.user_id,),
                        rollback_volume_directories,
                        volume_client,
                        prepared_volume_directories,
                    )
                finally:
                    get_git_session_store().discard_session(service_id)
            if _is_image_not_found_error(exc):
                if params.image is None:
                    raise DefaultImageNotConfiguredError(
                        "默认镜像不存在，请联系管理员解决"
                    ) from exc
                raise InvalidArgumentError(
                    "镜像不存在，请检查镜像字段或者默认镜像设置后再创建云端沙箱"
                ) from exc
            raise _RetryableSandboxCreateError(exc) from exc

        container_id = created.container_id
        try:
            get_git_session_store().bind_container_id(service_id, container_id)
        except Exception as exc:
            await _cleanup_created_container(
                container_id,
                service_id,
                prepared_volume_directories,
                volume_client,
            )
            raise ExternalDependencyError("绑定 Git 初始化会话失败") from exc

        created_at = _now_iso()
        get_git_session_store().set_session_created_at(service_id, created_at)
        expiration_hours, weekend_extended = _creation_expiration_hours(created_at, expiration_hours)
        row = ContainerRow(
            container_id=container_id,
            service_id=service_id,
            user_id=params.user_id,
            container_type=container_type,
            gitee_url=gitee_url,
            gitee_user=gitee_user,
            gitee_repository=gitee_repository,
            image=image,
            created_at=created_at,
            expiration_hours=expiration_hours,
            renew_count=0,
            authorize_general_account=params.authorize_general_account is True,
            auto_test_id=params.auto_test_id,
            source_business_id=params.source_business_id,
            task_type=params.task_type,
        )
        setattr(row, "gitee_branch", params.gitee_branch)
        try:
            await _commit_new_container(row, quota_reservation)
        except asyncio.CancelledError:
            try:
                await _cleanup_created_container(
                    container_id,
                    service_id,
                    prepared_volume_directories,
                    volume_client,
                )
            finally:
                await _remove_failed_create_record(container_id, quota_reservation)
            raise
        except Exception as exc:
            logger.exception("容器已创建但保存数据库记录失败: %s", container_id)
            try:
                await _cleanup_created_container(
                    container_id,
                    service_id,
                    prepared_volume_directories,
                    volume_client,
                )
            finally:
                await _remove_failed_create_record(container_id, quota_reservation)
            raise ExternalDependencyError("保存云端沙箱记录失败") from exc
        runtime_cache.discard(container_id)
        return container_id, created_at, expiration_hours, weekend_extended


async def _cleanup_failed_remote_create(container_name: str) -> None:
    """回收创建请求失败后可能已存在的远端容器。"""
    try:
        client = get_opensandbox_client()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "创建失败后初始化 OpenSandbox 清理客户端失败: %s: %s",
            type(exc).__name__,
            exc,
        )
        return
    try:
        remote_ids = await client.list_container_ids(
            metadata={
                **_instance_source_metadata(),
                "name": container_name,
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "创建失败后查找远端容器失败: %s: %s: %s",
            container_name,
            type(exc).__name__,
            exc,
        )
        return

    seen_ids: set[str] = set()
    for container_id in remote_ids:
        if not isinstance(container_id, str) or not container_id or container_id in seen_ids:
            continue
        seen_ids.add(container_id)
        try:
            await client.delete(container_id)
        except SandboxNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "创建失败后回收远端容器失败: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )


async def _resolve_image(params: CreateContainerParams) -> str:
    if params.image:
        return params.image
    image = await _cfg_default_image(params.container_type)
    if not image:
        raise DefaultImageNotConfiguredError("没有提供默认镜像，请联系管理员解决")
    return image


def _validate_required(
    params: CreateContainerParams,
    *,
    validate_gitee: bool = True,
) -> None:
    if not params.user_id or not params.user_id.strip():
        raise InvalidArgumentError("user_id 不能为空")
    ensure_user_not_blacklisted(params.user_id)
    gitee_values = (
        _normalise_optional_gitee_value(params.gitee_url),
        _normalise_optional_gitee_value(params.gitee_user),
        _normalise_optional_gitee_value(params.gitee_repository),
    )
    if validate_gitee and any(gitee_values) and not all(gitee_values):
        raise InvalidArgumentError(
            "gitee_url、gitee_user、gitee_repository 必须同时填写或同时为空"
        )
    _validate_resource_overrides(params)


def _validate_resource_overrides(params: CreateContainerParams) -> None:
    """校验 Create/Replace 共用的 CPU 与内存覆盖值。"""
    if params.cpu is not None and (
        isinstance(params.cpu, bool)
        or not isinstance(params.cpu, (int, float))
        or not math.isfinite(params.cpu)
        or params.cpu <= 0
    ):
        raise InvalidArgumentError("cpu 必须为正数")
    if params.memory is not None and (
        isinstance(params.memory, bool)
        or not isinstance(params.memory, int)
        or params.memory <= 0
    ):
        raise InvalidArgumentError("memory 必须为正整数")
    if params.cpu_r is not None and (
        isinstance(params.cpu_r, bool)
        or not isinstance(params.cpu_r, (int, float))
        or not math.isfinite(params.cpu_r)
        or params.cpu_r <= 0
    ):
        raise InvalidArgumentError("cpu_r 必须为正数")
    if params.memory_r is not None and (
        isinstance(params.memory_r, bool)
        or not isinstance(params.memory_r, int)
        or params.memory_r <= 0
    ):
        raise InvalidArgumentError("memory_r 必须为正整数")


def _validate_autotest_fields(params: CreateContainerParams) -> None:
    """Reject task metadata on non-Autotest types before creation side effects."""
    if params.auto_test_id is not None and not isinstance(params.auto_test_id, str):
        raise InvalidArgumentError("auto_test_id 必须为字符串")
    if params.source_business_id is not None and not isinstance(
        params.source_business_id,
        str,
    ):
        raise InvalidArgumentError("source_business_id 必须为字符串")
    if params.task_type is not None and (
        isinstance(params.task_type, bool) or not isinstance(params.task_type, int)
    ):
        raise InvalidArgumentError("task_type 必须为整数")

    if params.container_type is ContainerType.AUTOTEST_CLOUD:
        return
    if (
        params.auto_test_id is not None and params.auto_test_id.strip()
        or params.source_business_id is not None and params.source_business_id.strip()
        or params.task_type is not None
    ):
        raise InvalidArgumentError("Autotest 任务字段仅适用于 autotest_cloud 类型")


def _normalise_optional_gitee_value(value: Optional[str]) -> str:
    """将未填写或仅含空白的码云字段统一为空字符串。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidArgumentError("码云字段必须为字符串")
    if not value.strip():
        return ""
    return value


async def _resource_settings(
    params: CreateContainerParams,
) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve per-container limits and requests without inheriting source values."""
    default_cpu, default_memory, default_cpu_r, default_memory_r = await _cfg_resources()
    cpu = params.cpu if params.cpu is not None else default_cpu
    memory = params.memory if params.memory is not None else default_memory

    cpu_r_explicit = "cpu_r" in params.explicit_fields or params.cpu_r is not None
    memory_r_explicit = "memory_r" in params.explicit_fields or params.memory_r is not None
    if cpu_r_explicit and params.cpu_r is None:
        raise InvalidArgumentError("cpu_r 必须为正数")
    if memory_r_explicit and params.memory_r is None:
        raise InvalidArgumentError("memory_r 必须为正整数")

    cpu_r = params.cpu_r if cpu_r_explicit else min(default_cpu_r, cpu)
    memory_r = params.memory_r if memory_r_explicit else min(default_memory_r, memory)
    if cpu_r is None or cpu_r > cpu:
        raise InvalidArgumentError("cpu_r 不得大于 cpu")
    if memory_r is None or memory_r > memory:
        raise InvalidArgumentError("memory_r 不得大于 memory")

    limits = {"cpu": format(cpu, "g"), "memory": f"{memory}Gi"}
    requests = {"cpu": format(cpu_r, "g"), "memory": f"{memory_r}Gi"}
    return limits, requests


async def _check_creation_limits(
    repo: ContainerRepository,
    user_id: str,
    gitee_user: str,
    gitee_repository: str,
    container_type: ContainerType,
    *,
    reserve: bool = False,
) -> Optional[_CreationQuotaReservation]:
    """创建限制：管理员豁免，显式白名单可用个人额度兜底。

    计数口径：`running`/`pending` 计入、`stopped`/`business_deleted` 不计；
    当前以「非业务删除记录」计数（业务过期会先置 deleted_at 再停容器），
    手动停止的容器仍视作占用预留槽位。repository 模式按
    `user_id + (gitee_user, gitee_repository)` 区分仓库。
    数量/模式限制均按具体容器类型分别计数；共用默认镜像的 TestAgent 类型
    仍分别占用配额。全局数量上限跨类型汇总，排除管理员和显式白名单用户的容器。
    显式白名单仅在普通创建检查失败时按该用户跨类型的活跃记录数兜底，且不预留普通共享配额。
    """
    from application.whitelist import get_creation_policy

    async with _creation_reservation_lock:
        for reservation_id, entry in tuple(_creation_reservations.items()):
            if entry.pending_container_id is not None:
                # An earlier insert had an ambiguous commit result. Its writer has
                # exited; a fresh read determines whether DB state owns the count.
                await repo.get(entry.pending_container_id)
                _creation_reservations.pop(reservation_id, None)

        is_admin, personal_limit = await get_creation_policy(user_id)
        if is_admin:
            return None

        try:
            mode = settings.container_create_limit_mode
            if mode == "user":
                if await repo.count_active(
                    user_id=user_id,
                    container_type=container_type.value,
                ) >= 1:
                    raise LimitReachedError(
                        "当前不允许同一用户创建多个同类型云端沙箱",
                        code="container_mode_limit_reached",
                    )
            elif mode == "repository":
                if await repo.count_active(
                    user_id=user_id,
                    gitee_repository=gitee_repository,
                    gitee_user=gitee_user,
                    container_type=container_type.value,
                ) >= 1:
                    raise LimitReachedError(
                        "当前不允许同一用户为单个仓库创建多个同类型云端沙箱",
                        code="container_mode_limit_reached",
                    )
            else:
                raise BusinessConflictError(f"不支持的创建限制模式: {mode}")

            limit = await _cfg_count_limit()
            reserved = len(_creation_reservations)
            if 0 < limit <= await repo.count_active_quota_containers() + reserved:
                raise LimitReachedError(
                    "可用云端沙箱数量已达到上限",
                    code="container_global_limit_reached",
                )
        except LimitReachedError as exc:
            if personal_limit is None:
                raise
            if 0 < personal_limit <= await repo.count_active(user_id=user_id):
                exc.code = "container_personal_limit_reached"
                raise
            return None

        if not reserve or personal_limit is not None:
            return None
        reservation_id = uuid.uuid4().hex
        _creation_reservations[reservation_id] = _CreationReservationEntry(user_id)
        return _CreationQuotaReservation(reservation_id)


@asynccontextmanager
async def _creation_admission(
    user_id: str,
    gitee_user: str,
    gitee_repository: str,
    container_type: ContainerType,
) -> AsyncIterator[_CreationQuotaReservation]:
    """Serialize a user's create, then claim capacity and quota atomically."""
    async with _user_creation_locks.hold(user_id):
        waiting_queue.cancel_waiting_user(user_id)
        async with _backend_creation_capacity:
            reservation = _CreationQuotaReservation(None)
            try:
                async with session_scope() as session:
                    candidate = await _check_creation_limits(
                        ContainerRepository(session),
                        user_id,
                        gitee_user,
                        gitee_repository,
                        container_type,
                        reserve=True,
                    )
                    if candidate is not None:
                        reservation = candidate
                yield reservation
            finally:
                await _await_shielded_cleanup(reservation.release())


@asynccontextmanager
async def _backend_creation_admission(
    user_id: str,
    *,
    already_admitted: bool = False,
) -> AsyncIterator[None]:
    """Serialize actual backend creation for a user and acquire shared capacity."""
    if already_admitted:
        yield
        return
    async with _user_creation_locks.hold(user_id):
        waiting_queue.cancel_waiting_user(user_id)
        async with _backend_creation_capacity:
            yield


async def _commit_new_container(
    row: ContainerRow,
    reservation: _CreationQuotaReservation,
) -> None:
    """Persist a new record and atomically hand its reservation to DB counting."""
    async with _creation_reservation_lock:
        try:
            async with session_scope() as session:
                ContainerRepository(session).add(row)
        except BaseException:
            reservation.mark_uncertain_locked(row.container_id)
            raise
        reservation.handoff_locked()


async def _remove_failed_create_record(
    container_id: str,
    reservation: _CreationQuotaReservation,
) -> None:
    """Remove an ambiguous insert or leave it for the next quota reconciliation."""
    # noinspection broad-exception
    try:
        async with session_scope() as session:
            await ContainerRepository(session).delete(container_id)
        async with session_scope() as session:
            exists = await ContainerRepository(session).exists(container_id)
    except Exception:  # noqa: BLE001
        logger.exception("创建失败后核实数据库记录失败: %s", container_id)
        return
    if not exists:
        await reservation.resolve_uncertain()


# ---------------------------------------------------------------------------
# 状态查询与剩余时间（T6.7）
# ---------------------------------------------------------------------------
async def get_status(
    service_id: str,
    *,
    enforce_user_policy: bool = True,
) -> ContainerStatusView:
    """实时查询 OpenSandbox 获取状态信息；资源指标不可用时返回空值。"""
    row = await _require_active_service_record(
        service_id,
        enforce_user_policy=enforce_user_policy,
    )
    return await _get_status_for_row(row)


async def _get_status_for_row(row: ContainerRow) -> ContainerStatusView:
    """Read the shared runtime snapshot and refresh cold/stale data once."""
    if row.stop_at is not None:
        return _stopped_status_view(row)
    cached = runtime_cache.get_runtime(row.container_id)
    if cached is not None and cached.backend_state_available:
        now = time.monotonic()
        status_stale = (
            cached.status_sampled_at is None
            or now - cached.status_sampled_at >= STATUS_TTL_SECONDS
        )
        endpoint_stale = (
            cached.endpoint_sampled_at is None
            or now - cached.endpoint_sampled_at >= ENDPOINT_TTL_SECONDS
        )
        should_refresh = (
            status_stale
            and runtime_cache.retry_after(row.container_id, "status") == 0
        ) or (
            endpoint_stale
            and runtime_cache.retry_after(row.container_id, "endpoint") == 0
        )
        if should_refresh:
            refresh_version = runtime_cache.version(row.container_id)
            runtime_cache.schedule_singleflight(
                (
                    row.service_id,
                    row.container_id,
                    "runtime",
                    refresh_version,
                ),
                lambda: _refresh_runtime_entry(
                    row,
                    expected_version=refresh_version,
                ),
                on_error=lambda exc: _log_background_runtime_error(row, exc),
            )
        return _status_view_from_runtime(row, cached)

    if runtime_cache.retry_after(row.container_id, "status") > 0:
        raise ExternalDependencyError("运行状态暂不可用，请稍后重试")

    refresh_version = runtime_cache.version(row.container_id)
    runtime = await runtime_cache.run_singleflight(
        (
            row.service_id,
            row.container_id,
            "runtime",
            refresh_version,
        ),
        lambda: _refresh_runtime_entry(
            row,
            expected_version=refresh_version,
        ),
    )
    return _status_view_from_runtime(row, runtime)


def _status_view_from_runtime(
    row: ContainerRow,
    runtime: CachedRuntimeStatus,
) -> ContainerStatusView:
    runtime_status = runtime.runtime_status or runtime.status
    projected_git_status = get_git_session_store().ordinary_git_projection(
        row.service_id,
        row.git_fin_status,
    )
    business_status = resolve_container_status(projected_git_status, runtime_status)
    return ContainerStatusView(
        container_id=row.container_id,
        service_id=row.service_id,
        status=business_status,
        git_fin_status=get_public_git_fin_status(projected_git_status),
        container_type=row.container_type,
        endpoint=runtime.endpoint,
        api_url=(
            runtime.api_url
            if business_status is ContainerStatus.RUNNING
            else None
        ),
        novnc_url=runtime.novnc_url,
        started_at=runtime.started_at,
        expires_at=add_hours_to_iso(row.created_at, row.expiration_hours),
        renew_count=row.renew_count,
        cpu_usage=(
            runtime.cpu_usage
            if business_status is ContainerStatus.RUNNING
            else None
        ),
        memory_usage=(
            runtime.memory_usage
            if business_status is ContainerStatus.RUNNING
            else None
        ),
        gitee_url=row.gitee_url,
        gitee_branch=row.gitee_branch,
        api_token=row.api_token,
        gitee_user=row.gitee_user,
        gitee_repository=row.gitee_repository,
        auto_test_id=row.auto_test_id,
        source_business_id=row.source_business_id,
        task_type=row.task_type,
        file_share_url=_build_file_share_url(row.file_share_key),
    )


def _log_background_runtime_error(row: ContainerRow, exc: BaseException) -> None:
    if isinstance(exc, ContainerNotFoundError):
        return
    logger.warning(
        "后台运行状态刷新失败: %s: %s: %s",
        row.container_id,
        type(exc).__name__,
        exc,
    )


async def _refresh_runtime_entry(
    row: ContainerRow,
    *,
    expected_version: Optional[int] = None,
) -> CachedRuntimeStatus:
    container_id = row.container_id
    expected_version = (
        runtime_cache.version(container_id)
        if expected_version is None
        else expected_version
    )
    previous = runtime_cache.get_runtime(container_id)
    now = time.monotonic()
    status_due = (
        previous is None
        or not previous.backend_state_available
        or previous.status_sampled_at is None
        or now - previous.status_sampled_at >= STATUS_TTL_SECONDS
    ) and (
        previous is None or runtime_cache.retry_after(container_id, "status") == 0
    )
    endpoints_due = (
        previous is None
        or previous.endpoint_sampled_at is None
        or now - previous.endpoint_sampled_at >= ENDPOINT_TTL_SECONDS
    ) and (
        previous is None or runtime_cache.retry_after(container_id, "endpoint") == 0
    )
    if previous is not None and not status_due and not endpoints_due:
        return previous

    status_override = None
    status_sampled_at = previous.status_sampled_at if previous is not None else None
    if status_due:
        try:
            statuses, status_sampled_at = await list_runtime_statuses()
        except Exception as exc:  # noqa: BLE001
            delay = runtime_cache.record_failure(container_id, "status")
            logger.warning(
                "运行状态列表刷新失败，将在 %.0f 秒后重试: %s",
                delay,
                container_id,
            )
            _raise_backend_service_error("获取容器状态", exc)
        status_override = statuses.get(container_id)
        if status_override is None:
            try:
                status_override, status_sampled_at = await get_status_for_list_omission(
                    container_id, status_sampled_at, expected_version
                )
            except SandboxNotFoundError as exc:
                marked_deleted = await mark_missing_container_business_deleted(
                    container_id,
                    expected_version=expected_version,
                    expected_service_id=row.service_id,
                )
                if not marked_deleted and runtime_cache.version(container_id) != expected_version:
                    raise ExternalDependencyError("容器生命周期已变更，请重试") from exc
                raise ContainerNotFoundError("云端沙箱后端不存在") from exc
            except Exception as exc:  # noqa: BLE001
                if previous is None:
                    _raise_backend_service_error("获取容器状态", exc)
                status_due = False
                endpoints_due = False
                status_sampled_at = previous.status_sampled_at
        if status_override is None and previous is not None:
            # A paginated list omission is not an item-level NotFound signal.
            status_due = False
            status_sampled_at = previous.status_sampled_at
        elif status_override is None:
            raise ExternalDependencyError(
                "当前后端未出现在批量状态列表中，请稍后重试"
            )
    if status_override is None and previous is not None:
        cached_status = previous.runtime_status or previous.status
        status_override = SandboxStatus(
            state=cached_status.value,
            transitioned_at=previous.started_at,
        )
    if status_override is None:
        raise ExternalDependencyError("当前后端没有可用的批量运行状态")

    try:
        snapshot = await fetch_coalesced_runtime_snapshot(
            row.service_id,
            container_id,
            row.container_type,
            include_endpoints=endpoints_due,
            status_override=status_override,
            expected_version=expected_version,
        )
    except SandboxNotFoundError as exc:
        await mark_missing_container_business_deleted(
            container_id,
            expected_version=expected_version,
            expected_service_id=row.service_id,
        )
        current_record = await _get_service_record_snapshot(row.service_id)
        if current_record is not None and current_record.stop_at is not None:
            return runtime_cache.get_runtime(container_id) or CachedRuntimeStatus(
                status=ContainerStatus.STOPPED,
                runtime_status=ContainerStatus.STOPPED,
                status_sampled_at=time.monotonic(),
            )
        raise ContainerNotFoundError("云端沙箱后端不存在") from exc
    except Exception as exc:  # noqa: BLE001
        category = "status" if status_due else "endpoint"
        delay = runtime_cache.record_failure(container_id, category)
        logger.warning(
            "运行时缓存刷新失败，将在 %.0f 秒后重试: %s (%s)",
            delay,
            container_id,
            category,
        )
        _raise_backend_service_error("获取容器状态", exc)

    status = snapshot.status
    runtime_status = map_runtime_state(status.state)
    ssh_port = Constants.CONTAINER_SSH_PORT.value
    endpoint_error = snapshot.endpoint_errors.get(ssh_port)
    if isinstance(endpoint_error, SandboxNotFoundError):
        await mark_missing_container_business_deleted(
            container_id,
            expected_version=expected_version,
            expected_service_id=row.service_id,
        )
        raise ContainerNotFoundError("云端沙箱后端不存在") from endpoint_error
    if endpoint_error is not None:
        delay = runtime_cache.record_failure(container_id, "endpoint")
        logger.warning(
            "SSH 端点刷新失败，将在 %.0f 秒后重试: %s",
            delay,
            container_id,
        )
        _raise_backend_service_error("获取容器端点", endpoint_error)

    ssh_endpoint = snapshot.endpoints.get(ssh_port) if endpoints_due else None
    endpoint = (
        ssh_endpoint.endpoint
        if ssh_endpoint is not None
        else (previous.endpoint if previous is not None else None)
    )
    api_url = previous.api_url if previous is not None else None
    endpoint_refresh_failed = False
    if runtime_status is not ContainerStatus.RUNNING:
        api_url = None
    elif endpoints_due:
        api_port = Constants.CONTAINER_TSCODE_API_PORT.value
        api_error = snapshot.endpoint_errors.get(api_port)
        if isinstance(api_error, SandboxNotFoundError):
            await mark_missing_container_business_deleted(
                container_id,
                expected_version=expected_version,
                expected_service_id=row.service_id,
            )
            raise ContainerNotFoundError("云端沙箱后端不存在") from api_error
        api_endpoint = snapshot.endpoints.get(api_port)
        if api_error is None:
            api_url = (
                api_endpoint.endpoint or None
                if api_endpoint is not None
                else None
            )
        else:
            runtime_cache.record_failure(container_id, "endpoint")
            endpoint_refresh_failed = True

    novnc_url = previous.novnc_url if previous is not None else None
    if endpoints_due:
        novnc_endpoint = snapshot.endpoints.get(NOVNC_PORT)
        novnc_url = build_novnc_url(
            novnc_endpoint.endpoint if novnc_endpoint is not None else None
        )
    cpu_usage, memory_usage = (
        (previous.cpu_usage, previous.memory_usage)
        if previous is not None and runtime_status is ContainerStatus.RUNNING
        else (None, None)
    )
    updated = CachedRuntimeStatus(
        status=resolve_container_status(row.git_fin_status, runtime_status),
        endpoint=endpoint,
        api_url=api_url,
        started_at=(
            status.transitioned_at
            if status_due
            else (previous.started_at if previous is not None else None)
        ),
        cpu_usage=cpu_usage,
        memory_usage=memory_usage,
        git_fin_status=get_public_git_fin_status(row.git_fin_status),
        runtime_status=runtime_status,
        metrics_sampled_at=(
            previous.metrics_sampled_at if previous is not None else None
        ),
        novnc_url=novnc_url,
        status_sampled_at=(
            status_sampled_at
        ),
        endpoint_sampled_at=(
            now
            if endpoints_due and not endpoint_refresh_failed
            else (previous.endpoint_sampled_at if previous else None)
        ),
    )
    if status_due:
        runtime_cache.record_success(container_id, "status")
    if endpoints_due and not endpoint_refresh_failed:
        runtime_cache.record_success(container_id, "endpoint")
    if not runtime_cache.publish_runtime(container_id, updated, expected_version):
        latest = await _get_service_record_snapshot(row.service_id)
        if (
            latest is not None
            and latest.deleted_at is None
            and latest.container_id != container_id
        ):
            return await _refresh_runtime_entry(latest)
        cached_runtime = runtime_cache.get_runtime(container_id)
        if cached_runtime is not None:
            return cached_runtime
        raise ContainerNotFoundError("云端沙箱后端已变更")
    return updated


def _stopped_status_view(row: ContainerRow) -> ContainerStatusView:
    """Build a stopped view without probing a deliberately deleted backend."""
    from scheduler.lifecycle import get_cached_status

    cached_status = get_cached_status(row.container_id)
    projected_git_status = get_git_session_store().ordinary_git_projection(
        row.service_id,
        row.git_fin_status,
    )
    lifecycle_status = (
        ContainerStatus.PENDING
        if cached_status is ContainerStatus.PENDING
        else ContainerStatus.STOPPED
    )
    return ContainerStatusView(
        container_id=row.container_id,
        service_id=row.service_id,
        status=resolve_container_status(projected_git_status, lifecycle_status),
        renew_count=row.renew_count,
        container_type=row.container_type,
        started_at=None,
        api_url=None,
        expires_at=add_hours_to_iso(row.created_at, row.expiration_hours),
        gitee_url=row.gitee_url,
        gitee_branch=row.gitee_branch,
        api_token=row.api_token,
        gitee_user=row.gitee_user,
        gitee_repository=row.gitee_repository,
        git_fin_status=get_public_git_fin_status(projected_git_status),
        auto_test_id=row.auto_test_id,
        source_business_id=row.source_business_id,
        task_type=row.task_type,
        file_share_url=_build_file_share_url(row.file_share_key),
    )


async def _get_service_record_snapshot(service_id: str) -> Optional[ContainerRow]:
    async with session_scope() as session:
        return await ContainerRepository(session).get_by_service_id(service_id)


async def get_container_logs(service_id: str) -> str:
    """读取指定容器日志；管理员可读取仍保留的业务删除记录。"""
    async with session_scope() as session:
        row = await _require_service_record(
            ContainerRepository(session),
            service_id,
            include_deleted=True,
        )
        container_id = row.container_id

    try:
        logs: str | bytes = await get_opensandbox_client().get_logs(container_id)
        return normalize_log_text(logs)
    except SandboxNotFoundError as exc:
        raise ContainerNotFoundError("云端沙箱后端不存在") from exc
    except Exception as exc:
        _raise_backend_service_error("获取容器日志错误", exc)


# ---------------------------------------------------------------------------
# 容器操作（T6.3）
# ---------------------------------------------------------------------------
async def start(service_id: str) -> None:
    """启动容器；后端已被删除时按原服务记录重建。"""
    async with lifecycle_guard(service_id):
        row = await _require_active_service_record(service_id)
        container_id = row.container_id
        try:
            await get_opensandbox_client().start(container_id)
        except SandboxNotFoundError:
            await _persist_stop_intent(service_id, container_id)
            from scheduler.lifecycle import mark_container_start_requested, mark_container_stopped

            mark_container_start_requested(container_id)
            try:
                new_container_id = await _rebuild_backend(service_id)
            except Exception:
                mark_container_stopped(container_id)
                raise
            mark_container_start_requested(new_container_id)
            return
        except SandboxFailedError as exc:
            raise BusinessConflictError("失败状态的云端沙箱不能直接启动，请先删除后重新创建") from exc
        except Exception as exc:
            _raise_backend_service_error("启动容器", exc)
        await _clear_stop_intent(service_id, container_id)
        from scheduler.lifecycle import mark_container_start_requested

        mark_container_start_requested(container_id)


async def stop(service_id: str) -> None:
    """物理删除运行后端并保留业务记录和 PVC 卷。"""
    async with lifecycle_guard(service_id):
        row = await _require_active_service_record(service_id)
        container_id = row.container_id
        await _persist_stop_intent(service_id, container_id)
        from scheduler.lifecycle import mark_container_stop_requested

        mark_container_stop_requested(container_id)
        try:
            await get_opensandbox_client().delete(container_id)
        except SandboxNotFoundError:
            pass
        except Exception as exc:
            _raise_backend_service_error("停止容器", exc)
        from scheduler.lifecycle import mark_container_stopped

        mark_container_stopped(container_id)


async def restart(service_id: str) -> None:
    """重启容器；仅缺失后端时重建，正常 Restart 保持原 ID。"""
    async with lifecycle_guard(service_id):
        row = await _require_active_service_record(service_id)
        container_id = row.container_id
        try:
            await get_opensandbox_client().restart(container_id)
        except SandboxNotFoundError:
            await _persist_stop_intent(service_id, container_id)
            from scheduler.lifecycle import mark_container_start_requested, mark_container_stopped

            mark_container_start_requested(container_id)
            try:
                new_container_id = await _rebuild_backend(service_id)
            except Exception:
                mark_container_stopped(container_id)
                raise
            mark_container_start_requested(new_container_id)
            return
        except SandboxFailedError as exc:
            raise BusinessConflictError("失败状态的云端沙箱不能直接重启，请先删除后重新创建") from exc
        except Exception as exc:
            _raise_backend_service_error("重启容器", exc)
        await _clear_stop_intent(service_id, container_id)
        from scheduler.lifecycle import mark_container_start_requested

        mark_container_start_requested(container_id)


# ---------------------------------------------------------------------------
# 业务删除（T6.4）
# ---------------------------------------------------------------------------
async def business_delete(service_id: str) -> None:
    """业务删除：物理删除后端并将记录和卷保留到 retention 到期。

    已业务删除的容器再次删除一律视为不存在（404 语义，v4 §14.9 由最新约定覆盖）。
    """
    async with lifecycle_guard(service_id):
        await _business_delete_locked(service_id)


async def business_delete_if_expired(container_id: str) -> bool:
    """在生命周期锁内重检到期时间，并删除仍有效的候选服务。"""
    async with session_scope() as session:
        candidate = await ContainerRepository(session).get(container_id)
    if candidate is None:
        return False
    service_id = candidate.service_id
    async with lifecycle_guard(service_id):
        async with session_scope() as session:
            current = await ContainerRepository(session).get(container_id)
            if (
                current is None
                or current.service_id != service_id
                or current.deleted_at is not None
            ):
                return False
            if current.expiration_hours <= 0:
                return False
            try:
                expires = add_hours_to_iso(current.created_at, current.expiration_hours)
                if expires is None or datetime.fromisoformat(expires) > _now():
                    return False
            except (TypeError, ValueError):
                logger.exception("业务删除时间字段非法，跳过容器: %s", container_id)
                return False
        return await _business_delete_locked(service_id)


async def get_renew_settings() -> tuple[int, int]:
    """通过配置层读取自动续期设置。"""
    async with _lifecycle_policy_lock:
        return await _cfg_get_renew_settings()


async def set_renew_settings(renew_time: int, renew_max: int) -> tuple[int, int]:
    """Update renewal policy under its short-lived coordination lock."""
    async with _lifecycle_policy_lock:
        return await _cfg_set_renew_settings(renew_time, renew_max)


async def get_expired_renewal_candidate(
    container_id: str,
) -> Optional[RenewalCandidate]:
    """查询 OpenCode 会话前重新核验容器是否符合续期条件。"""
    async with session_scope() as session:
        candidate = await ContainerRepository(session).get(container_id)
    if candidate is None:
        return None
    service_id = candidate.service_id
    async with lifecycle_guard(service_id):
        async with _lifecycle_policy_lock:
            _, renew_max = await _cfg_get_renew_settings()
            async with session_scope() as session:
                row = await ContainerRepository(session).get(container_id)
            if (
                row is None
                or row.service_id != service_id
                or row.deleted_at is not None
                or row.stop_at is not None
                or row.expiration_hours <= 0
                or row.renew_count >= renew_max
                or (
                    isinstance(row.git_fin_status, str)
                    and row.git_fin_status.startswith("failed_")
                )
            ):
                return None
            try:
                expires_at = add_hours_to_iso(row.created_at, row.expiration_hours)
                if expires_at is None or datetime.fromisoformat(expires_at) > _now():
                    return None
            except (TypeError, ValueError):
                logger.exception("自动续期候选时间字段非法，跳过容器: %s", container_id)
                return None
            return RenewalCandidate(
                service_id=row.service_id,
                container_id=row.container_id,
                created_at=row.created_at,
                expiration_hours=row.expiration_hours,
                renew_count=row.renew_count,
                user_id=row.user_id,
                gitee_url=row.gitee_url or "",
                gitee_user=row.gitee_user or "",
                gitee_repository=row.gitee_repository or "",
            )


async def auto_renew_expired_container(candidate: RenewalCandidate) -> bool:
    """策略允许时，原子延长未变化且已到期的服务有效期。"""
    async with lifecycle_guard(candidate.service_id):
        async with _lifecycle_policy_lock:
            renew_time, renew_max = await _cfg_get_renew_settings()
            async with session_scope() as session:
                repo = ContainerRepository(session)
                row = await repo.get_by_service_id(candidate.service_id)
                if (
                    row is None
                    or row.container_id != candidate.container_id
                    or row.created_at != candidate.created_at
                    or row.expiration_hours != candidate.expiration_hours
                    or row.renew_count != candidate.renew_count
                    or (row.gitee_url or "") != candidate.gitee_url
                    or (row.gitee_user or "") != candidate.gitee_user
                    or (row.gitee_repository or "") != candidate.gitee_repository
                    or row.deleted_at is not None
                    or row.stop_at is not None
                    or row.expiration_hours <= 0
                    or row.renew_count >= renew_max
                    or (
                        isinstance(row.git_fin_status, str)
                        and row.git_fin_status.startswith("failed_")
                    )
                ):
                    return False
                try:
                    expires_at = add_hours_to_iso(row.created_at, row.expiration_hours)
                    if expires_at is None or datetime.fromisoformat(expires_at) > _now():
                        return False
                except (TypeError, ValueError):
                    logger.exception(
                        "自动续期提交时发现非法时间字段: %s",
                        candidate.container_id,
                    )
                    return False
                renewed = await repo.renew_expiration_if_unchanged(
                    service_id=row.service_id,
                    container_id=row.container_id,
                    created_at=row.created_at,
                    expiration_hours=row.expiration_hours,
                    renew_count=row.renew_count,
                    git_fin_status=row.git_fin_status,
                    renew_time=renew_time,
                )
                renewed_container_id = row.container_id
        if renewed:
            from scheduler.lifecycle import reset_expiry_warning_cache

            reset_expiry_warning_cache(renewed_container_id)
        return renewed


async def business_delete_failed_container(
    service_id: str,
    expected_created_at: str,
) -> bool:
    """Recheck and delete a failed container whose creation grace period elapsed."""
    async with lifecycle_guard(service_id):
        async with _lifecycle_policy_lock:
            if not await _cfg_get_delete_failed_container():
                return False
            container_id = await _persist_business_delete_locked(
                service_id,
                expected_created_at=expected_created_at,
            )
        if container_id is None:
            return False
        await _finish_business_delete(service_id, container_id)
        return True


async def _business_delete_locked(
    service_id: str,
    *,
    expected_created_at: Optional[str] = None,
) -> bool:
    container_id = await _persist_business_delete_locked(
        service_id,
        expected_created_at=expected_created_at,
    )
    if container_id is None:
        return False
    await _finish_business_delete(service_id, container_id)
    return True


async def _persist_business_delete_locked(
    service_id: str,
    *,
    expected_created_at: Optional[str] = None,
) -> Optional[str]:
    """Persist the delete decision before releasing policy coordination."""
    async with session_scope() as session:
        repo = ContainerRepository(session)
        if expected_created_at is None:
            row = await _require_service_record(repo, service_id)
        else:
            candidate = await repo.get_by_service_id(service_id)
            if (
                candidate is None
                or candidate.deleted_at is not None
                or not isinstance(candidate.git_fin_status, str)
                or not candidate.git_fin_status.startswith("failed_")
                or candidate.created_at != expected_created_at
                or not _container_creation_grace_elapsed(candidate.created_at)
            ):
                return None
            row = candidate
        container_id = row.container_id
        await repo.business_delete(container_id, _now_iso())
    return container_id


async def _finish_business_delete(service_id: str, container_id: str) -> None:
    get_git_session_store().suspend_session(service_id)
    try:
        await get_opensandbox_client().delete(container_id)
    except SandboxNotFoundError:
        pass
    except Exception as exc:
        _raise_backend_service_error("删除容器", exc)
    async with session_scope() as session:
        await ContainerRepository(session).clear_stop_intent(container_id)
    from scheduler.lifecycle import discard_container_status

    discard_container_status(container_id)


def _container_creation_grace_elapsed(created_at: str) -> bool:
    """Return whether a container has existed for at least fifteen minutes."""
    try:
        created = datetime.fromisoformat(created_at)
    except (TypeError, ValueError):
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=_TZ)
    return created + timedelta(minutes=15) <= _now()


# ---------------------------------------------------------------------------
# 恢复（T6.5，仅管理 API）
# ---------------------------------------------------------------------------
async def restore(service_id: str, expiration_hours: int) -> ContainerStatusView:
    """恢复：清除 `deleted_at`、重写时间并启动或重建后端。

    `authorize_general_account` 不重新指定，保持原值（变更 #2）。
    """
    _validate_expiration_hours(expiration_hours)
    async with lifecycle_guard(service_id):
        async with session_scope() as session:
            repo = ContainerRepository(session)
            row = await _require_service_record(
                repo,
                service_id,
                include_deleted=True,
            )
            if row.deleted_at is None:
                raise BusinessConflictError("云端沙箱未处于业务删除状态，无法恢复")
            container_id = row.container_id
            restored_at = _now_iso()
        try:
            await get_opensandbox_client().start(container_id)
        except SandboxNotFoundError:
            await _rebuild_backend(
                service_id,
                restore_data=(restored_at, expiration_hours),
            )
        except SandboxFailedError as exc:
            raise BusinessConflictError("失败状态的云端沙箱不能恢复") from exc
        except Exception as exc:
            _raise_backend_service_error("启动容器", exc)
        else:
            async with session_scope() as session:
                await ContainerRepository(session).business_restore(
                    container_id,
                    restored_at,
                    expiration_hours,
                )
            get_git_session_store().resume_suspended_session(service_id)
            from scheduler.lifecycle import mark_container_start_requested

            mark_container_start_requested(container_id)

    return await get_status(service_id)


async def _persist_stop_intent(service_id: str, container_id: str) -> None:
    """Commit the intent before an expected backend deletion or reconstruction."""
    async with session_scope() as session:
        repo = ContainerRepository(session)
        row = await repo.get_by_service_id(service_id)
        if row is None or row.deleted_at is not None or row.container_id != container_id:
            raise ContainerNotFoundError("云端沙箱不存在")
        if not await repo.set_stop_intent(container_id, row.stop_at or _now_iso()):
            raise ContainerNotFoundError("云端沙箱不存在")


async def _clear_stop_intent(service_id: str, container_id: str) -> None:
    async with session_scope() as session:
        row = await ContainerRepository(session).get_by_service_id(service_id)
        if row is not None and row.container_id == container_id and row.deleted_at is None:
            await ContainerRepository(session).clear_stop_intent(container_id)


# noinspection broad-exception
async def _rebuild_backend(
    service_id: str,
    *,
    restore_data: Optional[tuple[str, int]] = None,
    replacement: Optional[_ContainerReplacementPlan] = None,
    _creation_admitted: bool = False,
) -> str:
    """Create a backend for an existing service without cloning or reinitializing Git."""
    if restore_data is not None and replacement is not None:
        raise ValueError("Restore 与 Replace 不能共用后端重建")
    async with session_scope() as session:
        initial = await ContainerRepository(session).get_by_service_id(service_id)
    if initial is None:
        raise ContainerNotFoundError("云端沙箱不存在")
    async with (
        _backend_creation_admission(
            initial.user_id,
            already_admitted=_creation_admitted,
        ),
        _create_orphan_gate.creation(),
    ):
        async with session_scope() as session:
            row = await _require_service_record(
                ContainerRepository(session),
                service_id,
                include_deleted=restore_data is not None,
                enforce_user_policy=replacement is None,
            )
            if restore_data is None and row.deleted_at is not None:
                raise ContainerNotFoundError("云端沙箱不存在")
            previous_container_id = row.container_id
            user_id = row.user_id
            container_type = row.container_type
            service_image = replacement.image if replacement is not None else row.image
            git_user = row.gitee_user
            git_repository = row.gitee_repository
            git_branch = row.gitee_branch or ""
            git_url = row.gitee_url
            authorize_general_account = bool(row.authorize_general_account)
            if replacement is not None and (
                row.container_id != replacement.previous_container_id
                or row.deleted_at is not None
                or row.git_fin_status != "initialized"
            ):
                raise BusinessConflictError("替换目标在操作期间已变化")

        if replacement is None and not await image_service.check_image_pushed(service_image):
            raise ExternalDependencyError("目标镜像尚未推送")

        name = uuid.uuid4().hex[:12]
        if replacement is None:
            cpu, memory, cpu_r, memory_r = await _cfg_resources()
            resource_limits = {"cpu": format(cpu, "g"), "memory": f"{memory}Gi"}
            resource_requests = {
                "cpu": format(cpu_r, "g"),
                "memory": f"{memory_r}Gi",
            }
        else:
            resource_limits = replacement.resource_limits
            resource_requests = replacement.resource_requests
        volumes: Optional[list[SandboxVolume]] = None
        if settings.filebrowser_enabled:
            plan = build_volume_path_plan(user_id, service_id)
            volumes = build_sandbox_volumes(plan, settings.pvc_name or "")
        create_kwargs = _sandbox_create_kwargs(
            name=name,
            service_id=service_id,
            user_id=user_id,
            container_type=container_type,
            gitee_user=git_user,
            gitee_repository=git_repository,
            gitee_branch=git_branch,
            gitee_url=git_url,
            authorize_general_account=authorize_general_account,
            resource_limits=resource_limits,
            resource_requests=resource_requests,
            volumes=volumes,
            enable_testagent_auto_start=(
                replacement.enable_testagent_auto_start if replacement is not None else True
            ),
            skip_git=True,
        )

        client = get_opensandbox_client()
        try:
            created = await client.create(service_image, **create_kwargs)
        except asyncio.CancelledError:
            await _cleanup_failed_remote_create(name)
            raise
        except Exception as exc:  # noqa: BLE001
            await _cleanup_failed_remote_create(name)
            _raise_backend_service_error("重建容器", exc)

        new_container_id = created.container_id
        store = get_git_session_store()
        session_rebound = False
        try:
            await _wait_for_container_running(client, new_container_id)
            if replacement is None:
                session_rebound = store.replace_container_id(
                    service_id,
                    previous_container_id,
                    new_container_id,
                )
            async with session_scope() as session:
                repo = ContainerRepository(session)
                if not await repo.replace_container_id(
                    service_id,
                    previous_container_id,
                    new_container_id,
                    restore=restore_data,
                    image=replacement.image if replacement is not None else None,
                    expiration_hours=(
                        replacement.expiration_hours_update
                        if replacement is not None
                        else None
                    ),
                    clear_api_token=True,
                    reset_renew_count=(
                        replacement is not None or restore_data is not None
                    ),
                ):
                    raise ContainerNotFoundError("云端沙箱记录已变化，无法更新后端 ID")
        except BaseException as exc:
            try:
                async with session_scope() as session:
                    current = await ContainerRepository(session).get_by_service_id(service_id)
                committed = current is not None and current.container_id == new_container_id
            except Exception:  # noqa: BLE001
                committed = False
                logger.exception("重建取消/失败后无法核实后端 ID: %s", service_id)

            if not committed:
                if session_rebound:
                    try:
                        store.replace_container_id(
                            service_id,
                            new_container_id,
                            previous_container_id,
                        )
                    except Exception:
                        logger.exception("重建失败后恢复 Git 会话绑定失败: %s", service_id)
                try:
                    await client.delete(new_container_id)
                except Exception:  # noqa: BLE001
                    logger.exception("重建失败后清理新后端容器失败: %s", new_container_id)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                if isinstance(exc, (ContainerNotFoundError, BusinessConflictError)):
                    raise
                _raise_backend_service_error("重建容器", cast(Exception, exc))

            if replacement is None and not session_rebound:
                try:
                    store.replace_container_id(
                        service_id,
                        previous_container_id,
                        new_container_id,
                    )
                except Exception:
                    logger.exception("确认重建提交后更新 Git 会话绑定失败: %s", service_id)
            if isinstance(exc, asyncio.CancelledError):
                if restore_data is not None:
                    store.resume_suspended_session(service_id)
                from scheduler.lifecycle import discard_container_status

                discard_container_status(previous_container_id)
                raise

        from scheduler.lifecycle import discard_container_status

        discard_container_status(previous_container_id)
        if restore_data is not None:
            store.resume_suspended_session(service_id)
        try:
            await client.wait_for_ssh(new_container_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _raise_backend_service_error("等待重建容器 SSH 就绪", exc)
        return new_container_id


# ---------------------------------------------------------------------------
# 立即删除（T6.6，仅管理 API）
# ---------------------------------------------------------------------------
async def permanent_delete(service_id: str) -> None:
    """立即删除：OpenSandbox Delete 物理删除底层容器 + 删除 SQLite 记录（v4 §11.4）。"""
    async with lifecycle_guard(service_id):
        async with session_scope() as session:
            row = await _require_service_record(
                ContainerRepository(session),
                service_id,
                include_deleted=True,
            )
            container_id = row.container_id
            user_id = row.user_id
            file_share_key = row.file_share_key
        try:
            await get_opensandbox_client().delete(container_id)
        except SandboxNotFoundError:
            # 远端已不存在，仍需清理本地卷和记录。
            pass
        except Exception as exc:
            _raise_backend_service_error("删除容器", exc)
        await cleanup_volume_for_container(user_id, service_id, file_share_key)
        async with session_scope() as session:
            current = await ContainerRepository(session).get_by_service_id(service_id)
            if current is not None and current.container_id == container_id:
                await ContainerRepository(session).delete(container_id)
    get_git_session_store().discard_session(service_id)


# ---------------------------------------------------------------------------
# 设置业务有效时长（T6.8）
# ---------------------------------------------------------------------------
async def set_expiration(service_id: str, expiration_hours: int) -> ExpirationView:
    """仅修改 `expiration_hours`，不重置 `created_at`；0 表示永不过期（v4 §14.8）。"""
    _validate_expiration_hours(expiration_hours)
    async with lifecycle_guard(service_id):
        async with session_scope() as session:
            repo = ContainerRepository(session)
            row = await _require_service_record(repo, service_id)
            container_id = row.container_id
            old_expiration_hours = row.expiration_hours
            await repo.update_expiration(container_id, expiration_hours)
            expiration = add_hours_to_iso(row.created_at, expiration_hours)
        from scheduler.lifecycle import reset_expiry_warning_cache

        reset_expiry_warning_cache(container_id)
        if 0 < old_expiration_hours < expiration_hours:
            from infra.zh_robot import notify

            notify(
                row.user_id,
                "沙箱续期通知",
                f"沙箱服务已被续期 {expiration_hours - old_expiration_hours} 小时",
                style=1,
            )
    return ExpirationView(
        container_id=container_id,
        service_id=service_id,
        expires_at=expiration,
    )


# ---------------------------------------------------------------------------
# 用户/容器映射
# ---------------------------------------------------------------------------
async def map_container_id(user_id: str, service_id: str) -> str:
    """按用户和服务 ID 返回当前可用后端 ID；已停止服务没有可映射后端。"""
    if not user_id or not user_id.strip():
        raise InvalidArgumentError("user_id 不能为空")
    if not service_id or not service_id.strip():
        raise InvalidArgumentError("service_id 不能为空")
    ensure_user_not_blacklisted(user_id)

    async with session_scope() as session:
        row = await ContainerRepository(session).get_by_service_id(service_id)
        if row is None or row.deleted_at is not None or row.stop_at is not None:
            raise ContainerNotFoundError("云端沙箱不存在")
        ensure_user_not_blacklisted(row.user_id)
        if row.user_id != user_id:
            raise ContainerNotFoundError("云端沙箱不存在")
        return row.container_id


# ---------------------------------------------------------------------------
# 业务条件查询（REST GET /containers）
# ---------------------------------------------------------------------------
async def query_container_ids(
    user_id: str,
    *,
    gitee_user: Optional[str] = None,
    gitee_repository: Optional[str] = None,
    gitee_branch: Optional[str] = None,
    container_type: Optional[ContainerType] = None,
) -> list[str]:
    """按业务条件查询 service ID（AND 组合，不含业务已删除）。

    `user_id` 必填：REST 端点无认证，禁止不带用户标识枚举全部容器。
    """
    if not user_id or not user_id.strip():
        raise InvalidArgumentError("user_id 不能为空")
    ensure_user_not_blacklisted(user_id)
    async with session_scope() as session:
        rows = await ContainerRepository(session).list_active(
            user_id=user_id,
            gitee_user=gitee_user,
            gitee_repository=gitee_repository,
            gitee_branch=gitee_branch,
            container_type=container_type.value if container_type is not None else None,
        )
        return [r.service_id for r in rows]


async def query_container_statuses(
    user_id: str,
    *,
    gitee_user: Optional[str] = None,
    gitee_repository: Optional[str] = None,
    gitee_branch: Optional[str] = None,
    container_type: Optional[ContainerType] = None,
) -> list[ContainerStatusView]:
    """按业务条件一次性批量查询容器状态视图（不含业务已删除）。

    `user_id` 必填：REST 端点无认证，禁止不带用户标识枚举全部容器。
    供客户端避免「先查 ID 列表、再逐个查状态」的多次往返。
    """
    if not user_id or not user_id.strip():
        raise InvalidArgumentError("user_id 不能为空")
    ensure_user_not_blacklisted(user_id)
    async with session_scope() as session:
        rows = await ContainerRepository(session).list_active(
            user_id=user_id,
            gitee_user=gitee_user,
            gitee_repository=gitee_repository,
            gitee_branch=gitee_branch,
            container_type=container_type.value if container_type is not None else None,
        )
    return list(await asyncio.gather(*(_get_status_for_row(row) for row in rows)))


async def list_user_container_files(user_id: str) -> list[UserContainerFilesView]:
    """List a user's retained file-bearing containers using admin runtime semantics."""
    if not user_id or not user_id.strip():
        raise InvalidArgumentError("user_id 不能为空")
    ensure_user_not_blacklisted(user_id)

    async with session_scope() as session:
        rows = await ContainerRepository(session).list_for_user(user_id)

    active_rows = [row for row in rows if row.deleted_at is None]

    async def read_runtime(row: ContainerRow) -> Optional[ContainerStatusView]:
        try:
            return await _get_status_for_row(row)
        except ContainerNotFoundError:
            return None

    runtime_views = await asyncio.gather(*(read_runtime(row) for row in active_rows))
    runtime_by_service = {
        row.service_id: runtime
        for row, runtime in zip(active_rows, runtime_views)
        if runtime is not None
    }

    views: list[UserContainerFilesView] = []
    for row in rows:
        if row.deleted_at is not None:
            views.append(
                UserContainerFilesView(
                    service_id=row.service_id,
                    container_type=row.container_type,
                    status="expired",
                    git_fin_status=get_public_git_fin_status(row.git_fin_status),
                    expires_at=add_hours_to_iso(row.created_at, row.expiration_hours),
                    file_share_url=_build_file_share_url(row.file_share_key),
                    gitee_user=row.gitee_user,
                    gitee_repository=row.gitee_repository,
                    gitee_url=row.gitee_url,
                    gitee_branch=row.gitee_branch,
                )
            )
            continue
        runtime = runtime_by_service.get(row.service_id)
        if runtime is None:
            continue
        admin_view = await _to_admin_view(row, runtime_view=runtime)
        views.append(
            UserContainerFilesView(
                service_id=admin_view.service_id,
                container_type=admin_view.container_type,
                status=admin_view.status.value,
                git_fin_status=admin_view.git_fin_status,
                expires_at=admin_view.expires_at,
                file_share_url=admin_view.file_share_url,
                gitee_user=admin_view.gitee_user,
                gitee_repository=admin_view.gitee_repository,
                gitee_url=admin_view.gitee_url,
                gitee_branch=admin_view.gitee_branch,
            )
        )
    return views


async def list_orphan_container_ids() -> list[str]:
    """查询带本服务来源标记、但数据库中没有记录的远端容器。"""
    async with _create_orphan_gate.orphan_operation():
        return await _list_orphan_container_ids_locked()


async def delete_orphan_containers(container_ids: list[str]) -> None:
    """删除指定孤儿容器；单个失败不影响其他合法 ID 的处理。"""
    requested_ids = _normalise_orphan_container_ids(container_ids)
    # 即使请求声称目标是孤儿容器，也先拒绝已登记黑名单用户的资源，避免
    # 以孤儿校验路径绕过 container_id 归属策略。
    for container_id in requested_ids:
        await _ensure_container_owner_allowed_if_present(container_id)
    not_orphan_ids: list[str] = []
    failed_ids: list[str] = []

    # 排空创建登记并阻止新登记，在独占区内重新比对、删除，避免误删瞬时资源。
    async with _create_orphan_gate.orphan_operation():
        orphan_ids = set(await _list_orphan_container_ids_locked())
        client = get_opensandbox_client()
        for container_id in requested_ids:
            if container_id not in orphan_ids:
                not_orphan_ids.append(container_id)
                continue
            try:
                await client.delete(container_id)
            except SandboxNotFoundError:
                # 目标在列表和删除之间消失时，最终状态已经满足。
                continue
            except Exception as exc:  # noqa: BLE001
                failed_ids.append(container_id)
                logger.error(
                    "删除孤儿容器失败: %s: %s: %s",
                    container_id,
                    type(exc).__name__,
                    exc,
                )

    if not_orphan_ids:
        details = ", ".join(not_orphan_ids)
        if failed_ids:
            details += f"；删除失败: {', '.join(failed_ids)}"
        raise InvalidArgumentError(f"以下云端沙箱不是孤儿容器: {details}")
    if failed_ids:
        raise ExternalDependencyError(
            f"以下孤儿容器删除失败: {', '.join(failed_ids)}"
        )


async def delete_sandboxes_by_pod_names(pod_names: list[str]) -> None:
    """按 K8s Pod 名称物理删除容器（仅管理 API）。

    直接 `kubectl delete pod` 会被 BatchSandbox 控制器重建（表现为「自动重启」）。
    本接口把 Pod 名称解析回 OpenSandbox 容器 ID 后调用管理面删除，连带删除
    BatchSandbox CR，Pod 不会被重建。已不存在的容器按幂等成功处理，并清理同 ID
    的本地数据库记录。
    """
    requested_names = _normalise_pod_names(pod_names)
    client = get_opensandbox_client()
    known_ids = await _list_managed_container_ids(client)
    invalid_names: list[str] = []
    failed_names: list[str] = []
    processed_ids: set[str] = set()
    resolved_ids: list[tuple[str, str]] = []

    for pod_name in requested_names:
        container_id = _resolve_container_id_from_pod_name(pod_name, known_ids)
        if container_id is None:
            invalid_names.append(pod_name)
            continue
        if container_id in processed_ids:
            continue
        processed_ids.add(container_id)
        resolved_ids.append((pod_name, container_id))

    # 先检查所有可解析的数据库归属，再执行任何远端删除，避免批量请求在
    # 命中黑名单资源后已经产生部分副作用。
    for _, container_id in resolved_ids:
        await _ensure_container_owner_allowed_if_present(container_id)

    for pod_name, container_id in resolved_ids:
        async with session_scope() as session:
            initial = await ContainerRepository(session).get(container_id)
        if initial is None:
            # An in-flight create holds this lock until its DB row is committed or
            # its remote resource is rolled back. Never classify that resource as
            # an orphan from a transient DB gap.
            async with _create_orphan_gate.orphan_operation():
                async with session_scope() as session:
                    current = await ContainerRepository(session).get(container_id)
                if current is None:
                    try:
                        await client.delete(container_id)
                    except SandboxNotFoundError:
                        pass
                    except Exception as exc:  # noqa: BLE001
                        failed_names.append(pod_name)
                        logger.error(
                            "按 Pod 名称删除容器失败: %s (%s): %s: %s",
                            pod_name,
                            container_id,
                            type(exc).__name__,
                            exc,
                        )
                    continue
                await _ensure_container_owner_allowed_if_present(container_id)
                service_id = current.service_id
        else:
            service_id = initial.service_id

        async with lifecycle_guard(service_id):
            async with session_scope() as session:
                current = await ContainerRepository(session).get(container_id)
            try:
                await client.delete(container_id)
            except SandboxNotFoundError:
                # 目标在解析和删除之间消失时，最终状态已经满足。
                pass
            except Exception as exc:  # noqa: BLE001
                failed_names.append(pod_name)
                logger.error(
                    "按 Pod 名称删除容器失败: %s (%s): %s: %s",
                    pod_name,
                    container_id,
                    type(exc).__name__,
                    exc,
                )
                continue
            if current is not None and current.service_id == service_id:
                await cleanup_volume_for_container(current.user_id, service_id)
                async with session_scope() as session:
                    latest = await ContainerRepository(session).get(container_id)
                    if latest is not None and latest.service_id == service_id:
                        await ContainerRepository(session).delete(container_id)

    if invalid_names:
        raise InvalidArgumentError(
            f"以下 Pod 名称无法解析为容器 ID: {', '.join(invalid_names)}"
        )
    if failed_names:
        raise ExternalDependencyError(
            f"以下 Pod 删除失败: {', '.join(failed_names)}"
        )


# ---------------------------------------------------------------------------
# 管理端容器完整查询与数量限制
# ---------------------------------------------------------------------------
async def list_admin_containers() -> list[AdminContainerView]:
    """列出全部容器，包括业务已删除记录。"""
    async with session_scope() as session:
        rows = await ContainerRepository(session).list_all()

    active_rows = [row for row in rows if row.deleted_at is None]

    async def read_runtime(row: ContainerRow) -> Optional[ContainerStatusView]:
        try:
            return await _get_status_for_row(row)
        except ContainerNotFoundError:
            return None

    runtime_views = await asyncio.gather(*(read_runtime(row) for row in active_rows))
    runtime_by_service = {
        row.service_id: runtime
        for row, runtime in zip(active_rows, runtime_views)
        if runtime is not None
    }
    views: list[AdminContainerView] = []
    for row in rows:
        runtime = runtime_by_service.get(row.service_id)
        if row.deleted_at is None and runtime is None:
            continue
        views.append(await _to_admin_view(row, runtime_view=runtime))
    return views


async def get_admin_container(service_id: str) -> AdminContainerView:
    """查询管理端容器完整信息；业务已删除记录仍可查询。"""
    async with session_scope() as session:
        row = await _require_service_record(
            ContainerRepository(session),
            service_id,
            include_deleted=True,
        )
    return await _to_admin_view(row)


async def get_container_limit() -> ContainerLimitView:
    """读取容器数量及资源限制配置。"""
    cpu, memory, cpu_r, memory_r = await _cfg_resources()
    return ContainerLimitView(
        container_limit=await _cfg_count_limit(),
        cpu=cpu,
        memory=memory,
        cpu_r=cpu_r,
        memory_r=memory_r,
        delete_failed_container=await _cfg_get_delete_failed_container(),
    )


async def set_container_limit(
    container_limit: int,
    *,
    cpu: float,
    memory: int,
    cpu_r: Optional[float] = None,
    memory_r: Optional[int] = None,
    delete_failed_container: Optional[bool] = None,
) -> ContainerLimitView:
    """设置容器数量及资源限制并返回最新限制视图。"""
    if (
        isinstance(container_limit, bool)
        or not isinstance(container_limit, int)
        or container_limit < 0
    ):
        raise InvalidArgumentError("container_limit 必须为非负整数")
    if (
        isinstance(cpu, bool)
        or not isinstance(cpu, (int, float))
        or not math.isfinite(cpu)
        or cpu <= 0
    ):
        raise InvalidArgumentError("cpu 必须为正数")
    if (
        isinstance(memory, bool)
        or not isinstance(memory, int)
        or memory <= 0
    ):
        raise InvalidArgumentError("memory 必须为正整数")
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
        raise InvalidArgumentError("cpu_r 必须为正数且不得大于 cpu")
    if (
        isinstance(memory_r, bool)
        or not isinstance(memory_r, int)
        or memory_r <= 0
        or memory_r > memory
    ):
        raise InvalidArgumentError("memory_r 必须为正整数且不得大于 memory")
    if delete_failed_container is not None and not isinstance(delete_failed_container, bool):
        raise InvalidArgumentError("delete_failed_container 必须为布尔值")
    await _cfg_set_count_limit(container_limit)
    await _cfg_set_resource_limits(cpu, memory, cpu_r=cpu_r, memory_r=memory_r)
    if delete_failed_container is not None:
        async with _lifecycle_policy_lock:
            await _cfg_set_delete_failed_container(delete_failed_container)
    return await get_container_limit()


async def get_admin_state() -> AdminStateView:
    """读取未业务删除容器及白名单/管理员清单的基础统计。"""
    async with session_scope() as session:
        container_repo = ContainerRepository(session)
        whitelist_rows = await WhitelistUserRepository(session).list_all()
        admin_rows = await AdminUserRepository(session).list_all()
        containers = await container_repo.list_active()
        whitelist_ids = {row.user_id for row in whitelist_rows}
        admin_ids = {row.user_id for row in admin_rows}

    return AdminStateView(
        container_count=len(containers),
        whitelist_container_count=sum(row.user_id in whitelist_ids for row in containers),
        admin_container_count=sum(row.user_id in admin_ids for row in containers),
        whitelist_count=len(whitelist_ids),
        admin_count=len(admin_ids),
    )


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
async def _require_active_service_record(
    service_id: str,
    *,
    enforce_user_policy: bool = True,
) -> ContainerRow:
    """按公开 service ID 解析业务有效记录；不得回退匹配真实 container ID。"""
    async with session_scope() as session:
        return await _require_service_record(
            ContainerRepository(session),
            service_id,
            enforce_user_policy=enforce_user_policy,
        )


async def _require_service_record(
    repo: ContainerRepository,
    service_id: str,
    *,
    include_deleted: bool = False,
    enforce_user_policy: bool = True,
) -> ContainerRow:
    """按公开 service ID 取记录并统一执行黑名单/活跃状态校验。"""
    row = await repo.get_by_service_id(service_id)
    if row is None:
        raise ContainerNotFoundError("云端沙箱不存在")
    if enforce_user_policy:
        ensure_user_not_blacklisted(row.user_id)
    if not include_deleted and row.deleted_at is not None:
        raise ContainerNotFoundError("云端沙箱不存在")
    return row


async def _require_active_record(
    container_id: str,
    *,
    enforce_user_policy: bool = True,
) -> ContainerRow:
    """取业务有效（非业务已删除）容器记录；不存在或已业务删除抛 404 语义错误。"""
    async with session_scope() as session:
        row = await ContainerRepository(session).get(container_id)
    if row is None:
        raise ContainerNotFoundError("云端沙箱不存在")
    if enforce_user_policy:
        ensure_user_not_blacklisted(row.user_id)
    if row.deleted_at is not None:
        raise ContainerNotFoundError("云端沙箱不存在")
    return row


async def _ensure_container_owner_allowed_if_present(container_id: str) -> None:
    """校验已登记容器的用户；孤儿容器没有可确认的业务归属。"""
    async with session_scope() as session:
        row = await ContainerRepository(session).get(container_id)
    if row is not None:
        ensure_user_not_blacklisted(row.user_id)


def _normalise_pod_names(pod_names: list[str]) -> list[str]:
    """校验并去重 K8s Pod 名称，保留请求顺序。"""
    if not isinstance(pod_names, list) or not pod_names:
        raise InvalidArgumentError("pod_names 不能为空")

    result: list[str] = []
    seen: set[str] = set()
    for pod_name in pod_names:
        if not isinstance(pod_name, str) or not pod_name.strip():
            raise InvalidArgumentError("pod_name 不能为空")
        normalized = pod_name.strip()
        if normalized not in seen:
            result.append(normalized)
            seen.add(normalized)
    return result


async def _list_managed_container_ids(client: OpenSandboxClient) -> set[str]:
    """尽力获取带本服务来源标记的容器 ID；失败时返回空集合（仍可用 UUID 解析）。"""
    try:
        return set(
            await client.list_container_ids(
                metadata={_SOURCE_METADATA_KEY: _SOURCE_METADATA_VALUE}
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "按 Pod 名称删除时查询容器列表失败（改用名称解析）: %s: %s",
            type(exc).__name__,
            exc,
        )
        return set()


def _resolve_container_id_from_pod_name(
    pod_name: str,
    known_ids: set[str],
) -> Optional[str]:
    """将 K8s Pod 名称解析为 OpenSandbox 容器 ID。

    OpenSandbox 用随机 UUID4 作为容器 ID，其 BatchSandbox CR 与 Pod 名称前缀一致，
    Pod 名称形如 `<sandbox-id>-<随机后缀>`（多副本时可能还有索引段）。解析顺序：
    1. Pod 名称本身即容器 ID（已记录或本身为合法 UUID）；
    2. 与已知容器 ID 前缀匹配；
    3. 逐段去掉尾部生成后缀直到得到合法 UUID。
    """
    if pod_name in known_ids:
        return pod_name
    for known_id in known_ids:
        if pod_name.startswith(f"{known_id}-"):
            return known_id

    candidate = pod_name
    while candidate:
        if _is_uuid(candidate):
            return candidate
        head, separator, _ = candidate.rpartition("-")
        if not separator:
            return None
        candidate = head
    return None


def _is_uuid(value: str) -> bool:
    """判断字符串是否为合法 UUID（OpenSandbox 容器 ID 形态）。"""
    try:
        uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _normalise_orphan_container_ids(container_ids: list[str]) -> list[str]:
    """校验并去重孤儿容器 ID，保留请求顺序。"""
    if not isinstance(container_ids, list) or not container_ids:
        raise InvalidArgumentError("container_ids 不能为空")

    result: list[str] = []
    seen: set[str] = set()
    for container_id in container_ids:
        if not isinstance(container_id, str) or not container_id.strip():
            raise InvalidArgumentError("container_id 不能为空")
        normalized = container_id.strip()
        if normalized not in seen:
            result.append(normalized)
            seen.add(normalized)
    return result


async def _list_orphan_container_ids_locked() -> list[str]:
    """在孤儿独占区查询并返回孤儿 ID。"""
    try:
        remote_ids = await get_opensandbox_client().list_container_ids(
            metadata=_instance_source_metadata()
        )
    except Exception as exc:
        _raise_backend_service_error("查询孤儿容器", exc)

    async with session_scope() as session:
        stored_ids = set(await ContainerRepository(session).list_all_ids())

    orphan_ids: list[str] = []
    seen_ids: set[str] = set()
    for container_id in remote_ids:
        if (
            container_id
            and container_id not in stored_ids
            and container_id not in seen_ids
        ):
            orphan_ids.append(container_id)
            seen_ids.add(container_id)
    return orphan_ids


def _raise_backend_service_error(operation: str, exc: Exception) -> NoReturn:
    """将 OpenSandbox 故障记录为一条简洁错误，并统一映射为 HTTP 502。"""
    if not isinstance(exc, OpenSandboxError):
        logger.error(
            "OpenSandbox %s失败: %s: %s",
            operation,
            type(exc).__name__,
            exc,
        )
    raise ExternalDependencyError("云端沙箱后端依赖错误") from exc


def _raise_volume_creation_error(operation: str, exc: Exception) -> NoReturn:
    """将卷目录准备失败转换为安全的业务错误。"""
    if isinstance(exc, VolumePathConflictError):
        raise exc
    if isinstance(exc, FileBrowserConflictError):
        raise VolumePathConflictError("FileBrowser 卷路径已存在或发生冲突") from None
    logger.error("FileBrowser %s失败: %s", operation, type(exc).__name__)
    raise ExternalDependencyError("FileBrowser 依赖错误") from None


def _is_image_not_found_error(exc: Exception) -> bool:
    """判断 OpenSandbox 创建失败是否由镜像不存在导致。"""
    markers = (
        "image not found",
        "image_not_found",
        "image-not-found",
        "镜像不存在",
        "镜像未找到",
        "manifest unknown",
        "manifest_unknown",
        "errimagepull",
        "imagepullbackoff",
        "no such image",
        "pull access denied",
        "failed to pull image",
        "repository does not exist",
    )
    pending: list[BaseException] = [exc]
    visited: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))

        parts = [str(current)]
        error = getattr(current, "error", None)
        if error is not None:
            for attribute in ("code", "message"):
                value = getattr(error, attribute, None)
                if isinstance(value, str) and value:
                    parts.append(value)
        text = " ".join(parts).lower()
        if any(marker in text for marker in markers):
            return True
        if "image" in text and any(
            marker in text for marker in ("not found", "does not exist")
        ):
            return True

        cause = current.__cause__
        context = current.__context__
        if cause is not None:
            pending.append(cause)
        if context is not None:
            pending.append(context)
    return False


async def _to_admin_view(
    row: ContainerRow,
    *,
    runtime_view: Optional[ContainerStatusView] = None,
) -> AdminContainerView:
    cpu_usage: Optional[float] = None
    memory_usage: Optional[float] = None
    endpoint: Optional[str] = None
    api_url: Optional[str] = None
    novnc_url: Optional[str] = None
    started_at: Optional[str] = None
    # 有效期来自持久化业务字段，不能依赖运行时状态缓存。
    expires_at = add_hours_to_iso(row.created_at, row.expiration_hours)
    if row.deleted_at is not None:
        status = ContainerStatus.BUSINESS_DELETED
    else:
        projected_git_status = get_git_session_store().ordinary_git_projection(
            row.service_id,
            row.git_fin_status,
        )
        if runtime_view is not None:
            status = runtime_view.status
        else:
            runtime = await _get_admin_runtime(row)
            status = resolve_container_status(
                projected_git_status,
                runtime.status,
            )
            endpoint = runtime.endpoint
            api_url = runtime.api_url
            novnc_url = runtime.novnc_url
            started_at = runtime.started_at
            cpu_usage = runtime.cpu_usage
            memory_usage = runtime.memory_usage
        if runtime_view is not None:
            endpoint = runtime_view.endpoint
            api_url = runtime_view.api_url
            novnc_url = runtime_view.novnc_url
            started_at = runtime_view.started_at
            cpu_usage = runtime_view.cpu_usage
            memory_usage = runtime_view.memory_usage

    return AdminContainerView(
        container_id=row.container_id,
        service_id=row.service_id,
        image=row.image,
        container_type=row.container_type,
        user_id=row.user_id,
        gitee_url=row.gitee_url,
        api_token=row.api_token,
        gitee_user=row.gitee_user,
        gitee_repository=row.gitee_repository,
        gitee_branch=row.gitee_branch,
        created_at=row.created_at,
        expiration_hours=row.expiration_hours,
        renew_count=row.renew_count,
        authorize_general_account=bool(row.authorize_general_account),
        status=status,
        git_fin_status=get_public_git_fin_status(
            get_git_session_store().ordinary_git_projection(
                row.service_id,
                row.git_fin_status,
            )
        ),
        endpoint=endpoint,
        api_url=api_url,
        novnc_url=novnc_url,
        started_at=started_at,
        expires_at=expires_at,
        cpu_usage=cpu_usage,
        memory_usage=memory_usage,
        deleted_at=row.deleted_at,
        business_deleted=row.deleted_at is not None,
        auto_test_id=row.auto_test_id,
        source_business_id=row.source_business_id,
        task_type=row.task_type,
        file_share_url=_build_file_share_url(row.file_share_key),
    )


async def _get_admin_runtime(row: ContainerRow) -> ContainerStatusView:
    """Use the same cache freshness policy for admin and user status reads."""
    return await _get_status_for_row(row)
