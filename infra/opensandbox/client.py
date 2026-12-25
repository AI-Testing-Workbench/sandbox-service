"""
OpenSandbox 集成层（v4 §8）。

- 使用 OpenSandbox 官方 Python 包（异步 `Sandbox` / `SandboxManager`）作为客户端，封装于本模块；
  业务层与接口层不直接依赖原始包细节（v4 §8.1）。
- 容器日志通过 OpenSandbox 管理面 Diagnostics API 读取，日志范围由服务端决定。
- 容器资源指标属于可选附加信息，获取失败时返回空值，不影响容器状态查询。
- 连接地址与可选 API Key 来自环境变量（v4 §5.1 `TA_SS_OPENSANDBOX_*`）；未设置 Key 不发送（v4 §8.4）。
- 除资源指标的可选降级外，调用失败或不可达时 MUST 将底层详细错误写日志，对外只抛合理摘要（v4 §8.4）。
"""

from __future__ import annotations

import ast
import asyncio
import logging
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, TypeVar
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from httpx import AsyncClient as HttpxAsyncClient
from opensandbox.config import ConnectionConfig
from opensandbox.models.sandboxes import PVC
from opensandbox.models.sandboxes import SandboxFilter
from opensandbox.models.sandboxes import Volume as SdkVolume
from opensandbox.manager import SandboxManager
from opensandbox.sandbox import Sandbox

from config import Constants, settings
from infra.opensandbox.types import (
    CreatedSandbox,
    SandboxEndpoint,
    SandboxMetrics,
    SandboxRuntimeSnapshot,
    SandboxStatus,
    SandboxVolume,
)

logger = logging.getLogger(__name__)


class _SuppressSdkMetricsErrors(logging.Filter):
    """资源指标为可选信息，不让 SDK 的失败堆栈污染服务错误日志。"""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < logging.ERROR


# MetricsAdapter 在抛出异常前会自行记录 ERROR；只过滤 metrics logger，
# 保留 OpenSandbox 其他适配器的错误日志。保留 sync logger 名称以兼容旧版 SDK。
for _metrics_logger_name in (
    "opensandbox.adapters.metrics_adapter",
    "opensandbox.sync.adapters.metrics_adapter",
):
    logging.getLogger(_metrics_logger_name).addFilter(_SuppressSdkMetricsErrors())

__all__ = [
    "OpenSandboxClient",
    "OpenSandboxError",
    "normalize_log_text",
    "rewrite_loopback_endpoint",
    "SandboxFailedError",
    "SandboxNotFoundError",
]

#: 默认资源限额（服务端创建沙箱必需 `resourceLimits` 字段）
_DEFAULT_RESOURCE_LIMITS: dict[str, str] = {"cpu": "1", "memory": "1Gi"}
_DEFAULT_RESOURCE_REQUESTS: dict[str, str] = {"cpu": "1", "memory": "1Gi"}
_SANDBOX_LIST_PAGE_SIZE = 100
_METRICS_TIMEOUT_SECONDS = 2.0
_SSH_READY_TIMEOUT_SECONDS = 120.0
_SSH_PROBE_IO_TIMEOUT_SECONDS = 2.0
_SSH_PROBE_INTERVAL_SECONDS = 1.0
_SSH_EXECD_REQUEST_TIMEOUT_SECONDS = 125.0
_TIMEZONE = ZoneInfo(Constants.TIMEZONE.value)
_STOP_IDEMPOTENT_STATES = frozenset({
    "PAUSED",
    "FAILED",
    "EXITED",
    "STOPPED",
    "TERMINATED",
    "DEAD",
})

_T = TypeVar("_T")


def normalize_log_text(value: str | bytes) -> str:
    """将日志的真实字节或字符串形式字节归一化为 UTF-8 文本。"""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")

    if (
        len(value) >= 3
        and value.startswith("b")
        and value[1] in ("'", '"')
        and value.endswith(value[1])
    ):
        try:
            parsed = ast.literal_eval(value)
        except (SyntaxError, ValueError):
            return value[2:-1]
        if isinstance(parsed, bytes):
            return parsed.decode("utf-8", errors="replace")

    return value


def _to_sdk_volume(volume: SandboxVolume) -> SdkVolume:
    """将服务内部挂载描述转换为 SDK 的预存在 PVC Volume。"""
    return SdkVolume(
        name=volume.name,
        pvc=PVC(
            claimName=volume.claim_name,
            createIfNotExists=False,
            deleteOnSandboxTermination=False,
        ),
        mountPath=volume.mount_path,
        readOnly=volume.read_only,
        subPath=volume.sub_path,
    )


class OpenSandboxError(Exception):
    """OpenSandbox 调用失败时抛出的对外摘要错误（底层细节已写日志）。"""


class SandboxFailedError(OpenSandboxError):
    """远端容器处于 Failed 终态，不能通过 Resume 重新启动。"""


class SandboxNotFoundError(OpenSandboxError):
    """容器不存在（未找到 / 已被终止删除）；调用方可据此按「已删除 / 最终态」处理。"""


class OpenSandboxClient:
    """OpenSandbox 官方 Python 包客户端封装。"""

    def __init__(self, timeout: float = 30.0) -> None:
        self._config = ConnectionConfig(
            domain=settings.opensandbox_url,
            api_key=settings.opensandbox_api_key,
            request_timeout=timedelta(seconds=timeout),
            disable_metrics=True,
        )
        # Metrics are optional and can be unavailable when a sandbox is paused.
        # Keep a failed metrics probe from blocking lifecycle status requests.
        self._metrics_timeout = min(timeout, _METRICS_TIMEOUT_SECONDS)

    async def create(
        self,
        image: str,
        *,
        name: str,
        env: dict[str, str],
        metadata: Optional[dict[str, str]] = None,
        skip_health_check: bool = True,
        resource_limits: Optional[dict[str, str]] = None,
        resource_requests: Optional[dict[str, str]] = None,
        volumes: Optional[list[SandboxVolume]] = None,
    ) -> CreatedSandbox:
        """创建并自动启动容器（v4 §11.1）；`timeout=None` 表示生命周期由本服务管理。

        `resource_limits` 映射为 SDK `resource`，`resource_requests` 映射为
        `resource_requests`；CPU 使用无单位核心字符串，内存使用 `Gi` 字符串。
        两者均默认 `{"cpu": "1", "memory": "1Gi"}`，部分覆盖保留另一项默认值。
        """
        payload = {"name": name}
        if metadata:
            payload.update(metadata)
        try:
            create_kwargs: dict[str, Any] = {
                "env": env,
                "metadata": payload,
                "resource": {**_DEFAULT_RESOURCE_LIMITS, **(resource_limits or {})},
                "resource_requests": {
                    **_DEFAULT_RESOURCE_REQUESTS,
                    **(resource_requests or {}),
                },
                "timeout": None,
                "connection_config": self._config,
                "skip_health_check": skip_health_check,
                "entrypoint": [
                    "/bin/sh",
                    "-c",
                    (
                        "if [ -x /root/.start.sh ]; then "
                        "exec /root/.start.sh /usr/sbin/sshd -D -e; "
                        "else "
                        "printf '%s\\n' '/root/.start.sh not found' >&2; "
                        "fi"
                    ),
                ],
            }
            if volumes:
                create_kwargs["volumes"] = [_to_sdk_volume(volume) for volume in volumes]
            sandbox = await Sandbox.create(image, **create_kwargs)
            try:
                return CreatedSandbox(container_id=sandbox.id)
            finally:
                await sandbox.close()
        except Exception as exc:  # noqa: BLE001
            logger.error("OpenSandbox 创建容器失败: %s: %s", type(exc).__name__, exc)
            raise OpenSandboxError("创建容器失败") from exc

    async def list_container_ids(self, *, metadata: dict[str, str]) -> list[str]:
        """按 metadata 查询全部沙箱 ID，自动遍历 OpenSandbox 分页结果。"""
        infos = await self._list_sandbox_infos(metadata)
        return [info.id for info in infos]

    async def list_container_statuses(
        self,
        *,
        metadata: dict[str, str],
        semaphore: asyncio.Semaphore | None = None,
    ) -> dict[str, SandboxStatus]:
        """List status and transition time for all sandboxes matching metadata."""
        infos = await self._list_sandbox_infos(metadata, semaphore=semaphore)
        return {
            info.id: SandboxStatus(
                state=info.status.state,
                reason=info.status.reason,
                message=info.status.message,
                transitioned_at=(
                    _to_timezone_iso(info.status.last_transition_at)
                    if info.status.last_transition_at is not None
                    else None
                ),
            )
            for info in infos
        }

    async def _list_sandbox_infos(
        self,
        metadata: dict[str, str],
        *,
        semaphore: asyncio.Semaphore | None = None,
    ) -> list[Any]:
        """List matching sandbox records with bounded concurrent page reads."""
        try:
            limit = Constants.OPENSANDBOX_STATUS_REFRESH_CONCURRENCY.value
            page_limiter = semaphore or asyncio.Semaphore(limit)
            manager = await SandboxManager.create(connection_config=self._config)
            async with manager:
                async def fetch_page(page: int) -> tuple[list[Any], int]:
                    async with page_limiter:
                        page_result = await manager.list_sandbox_infos(
                            SandboxFilter(
                                metadata=metadata,
                                page=page,
                                page_size=_SANDBOX_LIST_PAGE_SIZE,
                            )
                        )
                    infos = [
                        info
                        for info in page_result.sandbox_infos
                        if all(
                            (info.metadata or {}).get(key) == value
                            for key, value in metadata.items()
                        )
                    ]
                    return infos, int(page_result.pagination.total_pages)

                first_page, total_pages = await fetch_page(1)
                total_pages = max(1, total_pages)
                sandbox_infos = list(first_page)
                for start_page in range(2, total_pages + 1, limit):
                    pages = range(start_page, min(start_page + limit, total_pages + 1))
                    results = await asyncio.gather(
                        *(fetch_page(page) for page in pages),
                        return_exceptions=True,
                    )
                    for result in results:
                        if isinstance(result, BaseException):
                            raise result
                        sandbox_infos.extend(result[0])
                return sandbox_infos
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "OpenSandbox 查询容器列表失败: %s: %s",
                type(exc).__name__,
                exc,
            )
            raise _classify(exc, "查询容器列表失败") from exc

    async def get_status(self, container_id: str) -> SandboxStatus:
        """获取容器运行状态（v4 §8.2 Get Status）。"""
        info = await self._run(container_id, "获取容器状态", lambda sb: sb.get_info())
        status = info.status
        return SandboxStatus(
            state=status.state,
            reason=status.reason,
            message=status.message,
            transitioned_at=(
                _to_timezone_iso(status.last_transition_at)
                if status.last_transition_at is not None
                else None
            ),
        )

    async def get_endpoint(self, container_id: str, port: int) -> SandboxEndpoint:
        """获取容器外部访问端点（v4 §8.2 Get Endpoint）。"""
        endpoint = await self._run(
            container_id,
            "获取容器端点",
            lambda sb: sb.get_endpoint(port),
        )
        return SandboxEndpoint(
            endpoint=endpoint.endpoint,
            headers=dict(endpoint.headers or {})
        )

    async def get_runtime_snapshot(
        self,
        container_id: str,
        endpoint_ports: tuple[int, ...],
        running_only_endpoint_ports: tuple[int, ...] = (),
        *,
        include_metrics: bool = False,
        include_endpoints: bool = True,
        status_override: Optional[SandboxStatus] = None,
    ) -> SandboxRuntimeSnapshot:
        """Fetch status and requested endpoints through one management adapter."""
        from opensandbox.adapters.factory import AdapterFactory
        from opensandbox.constants import DEFAULT_EXECD_PORT

        sandbox_service = AdapterFactory(self._config).create_sandbox_service()
        metrics_service: object | None = None
        try:
            status = status_override
            if status is None:
                try:
                    info = await sandbox_service.get_sandbox_info(container_id)
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "OpenSandbox 获取运行时快照失败: %s: %s: %s",
                        container_id,
                        type(exc).__name__,
                        exc,
                    )
                    raise _classify(exc, "获取容器运行时快照失败") from exc

                sdk_status = info.status
                status = SandboxStatus(
                    state=sdk_status.state,
                    reason=sdk_status.reason,
                    message=sdk_status.message,
                    transitioned_at=(
                        _to_timezone_iso(sdk_status.last_transition_at)
                        if sdk_status.last_transition_at is not None
                        else None
                    ),
                )
            ports = list(dict.fromkeys(endpoint_ports)) if include_endpoints else []
            if include_endpoints and status.state.strip().upper() == "RUNNING":
                ports.extend(
                    port for port in running_only_endpoint_ports if port not in ports
                )

            endpoints: dict[int, SandboxEndpoint] = {}
            endpoint_errors: dict[int, Exception] = {}
            for port in ports:
                try:
                    endpoint = await sandbox_service.get_sandbox_endpoint(
                        container_id,
                        port,
                        self._config.use_server_proxy,
                    )
                    endpoints[port] = SandboxEndpoint(
                        endpoint=endpoint.endpoint,
                        headers=dict(endpoint.headers or {}),
                    )
                except Exception as exc:  # noqa: BLE001
                    classified = _classify(exc, "获取容器端点失败")
                    logger.error(
                        "OpenSandbox 获取容器端点失败: %s port %s: %s: %s",
                        container_id,
                        port,
                        type(exc).__name__,
                        exc,
                    )
                    endpoint_errors[port] = classified

            metrics: Optional[SandboxMetrics] = None
            if include_metrics and status.state.strip().upper() == "RUNNING":
                try:
                    execd_endpoint = await sandbox_service.get_sandbox_endpoint(
                        container_id,
                        DEFAULT_EXECD_PORT,
                        self._config.use_server_proxy,
                    )
                    execd_endpoint = execd_endpoint.model_copy(
                        update={
                            "endpoint": rewrite_loopback_endpoint(
                                execd_endpoint.endpoint
                            )
                        }
                    )
                    metrics_config = self._config.model_copy(
                        update={
                            "request_timeout": timedelta(seconds=self._metrics_timeout),
                            "headers": dict(self._config.headers),
                        }
                    )
                    metrics_factory = AdapterFactory(metrics_config)
                    metrics_service = metrics_factory.create_metrics_service(
                        execd_endpoint
                    )
                    get_metrics = getattr(metrics_service, "get_metrics")
                    raw_metrics = await get_metrics(container_id)
                    metrics = _metrics_from_raw(raw_metrics, container_id)
                except Exception as exc:  # noqa: BLE001
                    classified = _classify(exc, "获取容器资源使用率失败")
                    if isinstance(classified, SandboxNotFoundError):
                        raise classified from exc
                    logger.debug(
                        "OpenSandbox 获取容器资源使用率失败（忽略）: %s: %s: %s",
                        container_id,
                        type(exc).__name__,
                        exc,
                    )

            return SandboxRuntimeSnapshot(
                status=status,
                endpoints=endpoints,
                endpoint_errors=endpoint_errors,
                metrics=metrics,
            )
        finally:
            try:
                await _close_sdk_service(metrics_service)
            finally:
                await _close_sdk_service(sandbox_service)

    async def get_metrics(self, container_id: str) -> Optional[SandboxMetrics]:
        """获取容器当前 CPU/内存使用率；指标不可用时返回空值。"""
        try:
            raw = await self._get_metrics_raw(container_id)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, SandboxNotFoundError):
                raise
            classified = _classify(exc, "获取容器资源使用率失败")
            if isinstance(classified, SandboxNotFoundError):
                raise classified from exc
            logger.debug(
                "OpenSandbox 获取容器资源使用率失败（忽略）: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )
            return None
        return _metrics_from_raw(raw, container_id)

    async def get_logs(self, container_id: str) -> str:
        """获取 OpenSandbox 管理面提供的容器日志正文。"""
        try:
            manager = await SandboxManager.create(connection_config=self._config)
            async with manager:
                result = await manager.get_diagnostic_logs(container_id, scope="container")
            if result.delivery != "inline" or result.content is None:
                raise ValueError("OpenSandbox did not return inline log content")
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "OpenSandbox 获取容器日志请求失败: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )
            if getattr(exc, "status_code", None) == 404:
                raise SandboxNotFoundError("获取容器日志失败") from exc
            raise OpenSandboxError("获取容器日志失败") from exc

        return normalize_log_text(result.content)

    async def has_uncommitted_or_unpushed_changes(
        self, container_id: str, repository_name: str
    ) -> bool:
        """检查 /app 下指定 Git 仓库是否有未提交或未推送变更。"""
        if (
            not repository_name
            or repository_name in {".", ".."}
            or "/" in repository_name
            or "\\" in repository_name
            or any(unicodedata.category(char) == "Cc" for char in repository_name)
        ):
            return False

        from opensandbox.adapters.factory import AdapterFactory
        from opensandbox.constants import DEFAULT_EXECD_PORT
        from opensandbox.models.execd import ExecutionHandlers, OutputMessage, RunCommandOpts

        repository_path = f"/app/{repository_name}"
        sandbox_service = None
        command_service = None
        try:
            factory = AdapterFactory(self._config)
            sandbox_service = factory.create_sandbox_service()
            endpoint = await asyncio.wait_for(
                sandbox_service.get_sandbox_endpoint(
                    container_id,
                    DEFAULT_EXECD_PORT,
                    self._config.use_server_proxy,
                ),
                timeout=5.0,
            )
            endpoint.endpoint = rewrite_loopback_endpoint(endpoint.endpoint)
            command_service = factory.create_command_service(endpoint)
            opts = RunCommandOpts(timeout=timedelta(seconds=5))
            root_result = await asyncio.wait_for(
                command_service.run(
                    [
                        "git",
                        "-c",
                        "core.fsmonitor=false",
                        "--no-optional-locks",
                        "-C",
                        repository_path,
                        "rev-parse",
                        "--show-toplevel",
                    ],
                    opts=opts,
                ),
                timeout=7.0,
            )
            if root_result.error or root_result.exit_code != 0:
                logger.debug("Git 仓库根目录检查失败: %s", container_id)
                return False
            root = "".join(
                getattr(message, "text", "")
                for message in root_result.logs.stdout
            ).rstrip("\r\n")
            if root != repository_path:
                return False

            has_changes = False

            async def capture_status(message: OutputMessage) -> None:
                nonlocal has_changes
                if message.text:
                    has_changes = True

            try:
                status_result = await asyncio.wait_for(
                    command_service.run(
                        [
                            "git",
                            "-c",
                            "core.fsmonitor=false",
                            "--no-optional-locks",
                            "-C",
                            repository_path,
                            "status",
                            "--porcelain",
                            "--untracked-files=normal",
                        ],
                        opts=opts,
                        handlers=ExecutionHandlers(
                            on_stdout=capture_status,
                            skip_accumulation=True,
                        ),
                    ),
                    timeout=7.0,
                )
                if status_result.error or status_result.exit_code != 0:
                    logger.debug("Git 状态检查失败: %s", container_id)
                elif has_changes:
                    return True
            except Exception as exc:  # noqa: BLE001
                logger.debug("Git 状态检查异常: %s [%s]", container_id, type(exc).__name__)

            ahead_result = await asyncio.wait_for(
                command_service.run(
                    [
                        "git",
                        "-c",
                        "core.fsmonitor=false",
                        "--no-optional-locks",
                        "-C",
                        repository_path,
                        "rev-list",
                        "--count",
                        "@{upstream}..HEAD",
                    ],
                    opts=opts,
                ),
                timeout=7.0,
            )
            if ahead_result.error or ahead_result.exit_code != 0:
                return False
            ahead = "".join(
                getattr(message, "text", "") for message in ahead_result.logs.stdout
            ).strip()
            return int(ahead) > 0
        except Exception as exc:  # noqa: BLE001
            logger.debug("Git 状态检查异常: %s [%s]", container_id, type(exc).__name__)
            return False
        finally:
            if command_service is not None:
                # noinspection broad-exception
                try:
                    await asyncio.wait_for(getattr(command_service, "aclose")(), timeout=5.0)
                except Exception:  # noqa: BLE001
                    pass
            if sandbox_service is not None:
                # noinspection broad-exception
                try:
                    await asyncio.wait_for(_close_sdk_service(sandbox_service), timeout=5.0)
                except Exception:  # noqa: BLE001
                    pass

    async def wait_for_ssh(self, container_id: str) -> None:
        """Wait for an SSH banner using one container-directed exec request."""
        from opensandbox.adapters.factory import AdapterFactory
        from opensandbox.constants import DEFAULT_EXECD_PORT
        from opensandbox.models.execd import RunCommandOpts

        # Keep the complete connect + banner read under one per-attempt deadline.
        probe = f"""import socket,sys,time
port=int(sys.argv[1]); deadline=time.monotonic()+{_SSH_READY_TIMEOUT_SECONDS}
while True:
 remaining=deadline-time.monotonic()
 if remaining<=0: sys.exit(124)
 attempt=min({_SSH_PROBE_IO_TIMEOUT_SECONDS},remaining); started=time.monotonic()
 try:
  sock=socket.create_connection(('127.0.0.1',port),timeout=attempt)
  with sock:
   banner=b''
   while len(banner)<4:
    left=attempt-(time.monotonic()-started)
    if left<=0: break
    sock.settimeout(left)
    chunk=sock.recv(4-len(banner))
    if not chunk: break
    banner+=chunk
   if banner==b'SSH-': print('SSH_READY'); sys.exit(0)
 except (OSError,TimeoutError): pass
 remaining=deadline-time.monotonic()
 if remaining>0: time.sleep(min({_SSH_PROBE_INTERVAL_SECONDS},remaining))
"""
        sandbox_service = None
        command_service = None
        try:
            factory = AdapterFactory(
                self._config.model_copy(
                    update={
                        "request_timeout": timedelta(
                            seconds=_SSH_EXECD_REQUEST_TIMEOUT_SECONDS
                        ),
                        "headers": dict(self._config.headers),
                    }
                )
            )
            sandbox_service = factory.create_sandbox_service()
            endpoint = await asyncio.wait_for(
                sandbox_service.get_sandbox_endpoint(
                    container_id,
                    DEFAULT_EXECD_PORT,
                    self._config.use_server_proxy,
                ),
                timeout=5.0,
            )
            endpoint.endpoint = rewrite_loopback_endpoint(endpoint.endpoint)
            command_service = factory.create_command_service(endpoint)
            execution = await asyncio.wait_for(
                command_service.run(
                    ["python3", "-c", probe, str(Constants.CONTAINER_SSH_PORT.value)],
                    opts=RunCommandOpts(
                        timeout=timedelta(seconds=_SSH_EXECD_REQUEST_TIMEOUT_SECONDS)
                    ),
                ),
                timeout=_SSH_EXECD_REQUEST_TIMEOUT_SECONDS,
            )
            output = "".join(
                getattr(message, "text", "") for message in execution.logs.stdout
            )
            if (
                execution.error is not None
                or execution.exit_code != 0
                or "SSH_READY" not in output
            ):
                raise OpenSandboxError("容器 SSH 未就绪或 exec 执行失败")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "OpenSandbox 等待 SSH 就绪失败: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )
            raise OpenSandboxError("等待容器 SSH 就绪失败") from exc
        finally:
            if command_service is not None:
                # noinspection broad-exception
                try:
                    close_command_service = getattr(command_service, "aclose", None)
                    if close_command_service is not None:
                        await asyncio.wait_for(close_command_service(), timeout=5.0)
                    else:
                        await asyncio.wait_for(
                            _close_sdk_service(command_service), timeout=5.0
                        )
                except Exception:  # noqa: BLE001
                    logger.warning("OpenSandbox SSH exec 客户端释放失败: %s", container_id)
            if sandbox_service is not None:
                # noinspection broad-exception
                try:
                    await asyncio.wait_for(
                        _close_sdk_service(sandbox_service), timeout=5.0
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("OpenSandbox SSH endpoint 客户端释放失败: %s", container_id)

    async def _get_metrics_raw(self, container_id: str) -> object:
        """通过直连 execd 端点获取 metrics；仅修正服务容器不可达的 loopback 主机。"""
        from opensandbox.constants import DEFAULT_EXECD_PORT
        from opensandbox.adapters.factory import AdapterFactory

        metrics_config = self._config.model_copy(
            update={
                "request_timeout": timedelta(seconds=self._metrics_timeout),
                "headers": dict(self._config.headers),
            }
        )
        factory = AdapterFactory(metrics_config)
        sandbox_service = factory.create_sandbox_service()
        metrics_service: object | None = None
        try:
            endpoint = await sandbox_service.get_sandbox_endpoint(
                container_id,
                DEFAULT_EXECD_PORT,
                False,
            )
            endpoint.endpoint = rewrite_loopback_endpoint(endpoint.endpoint)
            metrics_service = factory.create_metrics_service(endpoint)
            get_metrics = getattr(metrics_service, "get_metrics")
            return await get_metrics(container_id)
        finally:
            await _close_sdk_service(metrics_service)
            await _close_sdk_service(sandbox_service)

    async def start(self, container_id: str) -> None:
        """启动容器；缺失容器向应用层报告，供按需重建。"""
        try:
            current = await self.get_status(container_id)
        except SandboxNotFoundError:
            raise
        except OpenSandboxError:
            # 状态查询失败通常表示 OpenSandbox 不可达；不要继续 resume，
            # 否则一次请求会触发多次连接异常并产生重复日志。
            raise
        if current.state.strip().upper() == "RUNNING":
            return
        if current.state.strip().upper() == "FAILED":
            raise SandboxFailedError("Failed 状态的容器不能 Resume")
        try:
            sandbox = await Sandbox.resume(
                container_id,
                connection_config=self._config,
                skip_health_check=True,
            )
            await sandbox.close()
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc):
                raise SandboxNotFoundError("启动容器时远端容器不存在") from exc
            current_after_resume: Optional[SandboxStatus] = None
            # noinspection broad-exception
            try:
                current_after_resume = await self.get_status(container_id)
            except SandboxNotFoundError as status_exc:
                raise status_exc from exc
            except Exception:  # noqa: BLE001
                pass
            if (
                current_after_resume is not None
                and current_after_resume.state.strip().upper() == "RUNNING"
            ):
                return
            logger.error(
                "OpenSandbox 启动容器失败: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )
            raise OpenSandboxError("启动容器失败") from exc

    async def stop(self, container_id: str) -> None:
        """停止容器（v4 §11.3 Stop 幂等；容器不存在视为已停止）。"""
        try:
            # Stop 使用管理面 Pause，不连接容器或读取 execd endpoint；损坏容器
            # 仍可被停止，且不会因为 execd 不可用阻塞业务删除。
            manager = await SandboxManager.create(connection_config=self._config)
            async with manager:
                await manager.pause_sandbox(container_id)
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc) or await _is_in_state(
                self, container_id, _STOP_IDEMPOTENT_STATES
            ):
                return
            logger.error(
                "OpenSandbox 停止容器失败: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )
            raise OpenSandboxError("停止容器失败") from exc

    async def restart(self, container_id: str) -> None:
        """重启现存容器；缺失后端向应用层报告以触发原服务重建。"""
        try:
            current = await self.get_status(container_id)
        except SandboxNotFoundError:
            raise
        if current.state.strip().upper() == "FAILED":
            raise SandboxFailedError("Failed 状态的容器不能 Restart")
        await self.stop(container_id)
        await self.start(container_id)

    async def delete(self, container_id: str) -> None:
        """物理删除容器（v4 §11.4 Permanent Delete；已删除幂等成功）。"""
        try:
            manager = await SandboxManager.create(connection_config=self._config)
            async with manager:
                await manager.kill_sandbox(container_id)
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc):
                return
            logger.error(
                "OpenSandbox 删除容器失败: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )
            raise OpenSandboxError("删除容器失败") from exc

    async def _run(
        self,
        container_id: str,
        summary: str,
        op: Callable[[Sandbox], Awaitable[_T]],
    ) -> _T:
        """连接容器执行 `op` 并释放本地资源；异常记录详细日志后抛摘要。

        容器不存在时抛 `SandboxNotFoundError`（错误细节仍写日志），其余异常抛 `OpenSandboxError`。
        """
        try:
            sandbox = await Sandbox.connect(
                container_id,
                connection_config=self._config,
                skip_health_check=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "OpenSandbox %s 失败（连接）: %s: %s: %s",
                summary,
                container_id,
                type(exc).__name__,
                exc,
            )
            raise _classify(exc, f"{summary}失败") from exc
        try:
            return await op(sandbox)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "OpenSandbox %s 失败: %s: %s: %s",
                summary,
                container_id,
                type(exc).__name__,
                exc,
            )
            raise _classify(exc, f"{summary}失败") from exc
        finally:
            await sandbox.close()


def _classify(exc: Exception, summary: str) -> OpenSandboxError:
    """按异常内容分类对外错误：容器不存在 → `SandboxNotFoundError`，其余 → `OpenSandboxError`。"""
    if _is_not_found(exc):
        return SandboxNotFoundError(summary)
    return OpenSandboxError(summary)


def _is_not_found(exc: Exception) -> bool:
    """识别 OpenSandbox Docker/Kubernetes 明确报告的容器缺失。"""
    status_code = getattr(exc, "status_code", None)
    error = getattr(exc, "error", None)
    error_code = getattr(error, "code", None)
    return (
        status_code in (404, "404")
        and error_code in (
            "DOCKER::SANDBOX_NOT_FOUND",
            "KUBERNETES::SANDBOX_NOT_FOUND",
        )
    )


def _to_timezone_iso(value: datetime) -> str:
    """将 OpenSandbox 时间统一转换为系统配置时区的 ISO 字符串。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_TIMEZONE).isoformat()


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def rewrite_loopback_endpoint(endpoint: str) -> str:
    """Rewrite loopback endpoints for callers inside the service container."""
    parsed = urlsplit(endpoint)
    if not parsed.netloc:
        parsed = urlsplit(f"//{endpoint}")
    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOOPBACK_HOSTS:
        return endpoint

    server_url = settings.opensandbox_url
    server = urlsplit(server_url if "://" in server_url else f"//{server_url}")
    replacement_host = server.hostname
    if not replacement_host:
        return endpoint
    try:
        port = parsed.port
    except ValueError:
        return endpoint

    if ":" in replacement_host and not replacement_host.startswith("["):
        replacement_host = f"[{replacement_host}]"
    netloc = replacement_host if port is None else f"{replacement_host}:{port}"
    return urlunsplit(("", netloc, parsed.path, parsed.query, parsed.fragment)).lstrip("/")


async def _close_sdk_service(service: object | None) -> None:
    """释放官方 SDK 适配器持有的 HTTP 客户端。"""
    if service is None:
        return
    http_client = getattr(service, "_httpx_client", None)
    if isinstance(http_client, HttpxAsyncClient):
        await http_client.aclose()


def _metric_number(value: object, label: str) -> float:
    """将 SDK 指标字段转换为有限非负数字。"""
    if value is None or not isinstance(value, (int, float, str)):
        raise ValueError(f"{label}缺失")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label}非法: {value!r}") from exc
    if number < 0 or number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{label}非法: {value!r}")
    return number


def _metrics_from_raw(raw: object, container_id: str) -> Optional[SandboxMetrics]:
    if raw is None:
        return None
    try:
        cpu_usage = _metric_number(
            getattr(raw, "cpu_used_percentage", getattr(raw, "cpu_used_pct", None)),
            "CPU 使用率",
        )
        memory_total = _metric_number(
            getattr(raw, "memory_total_in_mib", getattr(raw, "mem_total_mib", None)),
            "内存总量",
        )
        memory_used = _metric_number(
            getattr(raw, "memory_used_in_mib", getattr(raw, "mem_used_mib", None)),
            "内存使用量",
        )
    except (TypeError, ValueError) as exc:
        logger.debug(
            "OpenSandbox 获取容器资源使用率失败: %s: %s: %s",
            container_id,
            type(exc).__name__,
            exc,
        )
        return None
    memory_usage = (memory_used / memory_total * 100) if memory_total > 0 else 0.0
    return SandboxMetrics(cpu_usage=cpu_usage, memory_usage=memory_usage)


async def _is_in_state(
    client: OpenSandboxClient,
    container_id: str,
    states: frozenset[str],
) -> bool:
    """操作失败后复核远端状态，避免把已达到目标状态的请求报为失败。"""
    try:
        status = await client.get_status(container_id)
    except SandboxNotFoundError:
        return True
    except OpenSandboxError:
        return False
    return status.state.strip().upper() in states
