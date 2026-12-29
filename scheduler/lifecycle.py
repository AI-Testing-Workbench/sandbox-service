"""
后台调度服务（v4 §13）。

- 单实例、独立于 REST 请求运行；由 `run_loop` 定时编排。
- **各类检查全部独立成可调用函数**（`expire_containers` / `purge_containers` /
  `refresh_status_cache`），可由管理 API 读取缓存；循环仅负责按周期编排。
- 调度扫描按业务状态排除已完成记录，重复扫描无副作用（v4 §13.2）。
- 运行状态写入进程内内存缓存（不写 SQLite），供管理 API 展示（v4 §13.2/§8.3）。
- 孤儿容器由管理员显式查询和删除，Scheduler 不扫描或自动删除。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional, TypeVar
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx

from config import Constants, get_delete_failed_container, settings
from application import container as _container
from application.runtime_cache import (
    ENDPOINT_TTL_SECONDS,
    CachedRuntimeStatus,
    runtime_cache,
)
from application.testagent_auth import fill_missing_api_tokens
from application.testagent_sessions import SessionCounts, get_session_counts
from application.waiting_queue import WaitingQueueItem, waiting_queue
from domain.errors import (
    ContainerNotFoundError,
    TestAgentAuthFailedError,
    TestAgentInvalidResponseError,
    TestAgentUnavailableError,
)
from domain.models import (
    ContainerStatus,
    get_public_git_fin_status,
    map_runtime_state,
    resolve_container_status,
)
from infra.db import session_scope
from infra.zh_robot.client import notify as notify_robot
from infra.opensandbox.client import (
    OpenSandboxError,
    SandboxNotFoundError,
    rewrite_loopback_endpoint,
)
from infra.opensandbox.types import SandboxMetrics, SandboxStatus
from infra.repositories import ContainerRepository

logger = logging.getLogger(__name__)

__all__ = [
    "expire_containers",
    "scan_expiry_warnings",
    "reset_expiry_warning_cache",
    "delete_failed_containers",
    "purge_containers",
    "refresh_status_cache",
    "compensate",
    "run_cycle",
    "run_loop",
    "run_waiting_queue_loop",
    "CachedRuntimeStatus",
    "mark_container_stop_requested",
    "mark_container_stopped",
    "mark_container_start_requested",
    "discard_container_status",
    "get_cached_status",
    "get_cached_runtime",
    "all_cached_statuses",
]

_TZ = ZoneInfo(Constants.TIMEZONE.value)
_TASK_RUNNING_TIMEOUT_SECONDS = 15.0
# Keep Scheduler side-effect fanout separate from create/status request limits.
_SCHEDULER_WORKER_COUNT = 8
_SCHEDULER_QUEUE_CAPACITY = _SCHEDULER_WORKER_COUNT * 2
_scheduler_cycle_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    asyncio.Lock,
] = weakref.WeakKeyDictionary()
_scheduler_cycle_locks_guard = threading.Lock()
_expiry_warning_lock = threading.Lock()


@dataclass
class _ExpiryWarningState:
    created_at: str
    expiration_hours: int
    warned_one_hour: bool = False
    warned_thirty_minutes: bool = False


_expiry_warning_cache: dict[str, _ExpiryWarningState] = {}


@dataclass(frozen=True)
class _ExpiryWarningCandidate:
    service_id: str
    container_id: str
    created_at: str
    expiration_hours: int
    deleted_at: Optional[str]


_WorkItem = TypeVar("_WorkItem")
_WorkResult = TypeVar("_WorkResult")


@dataclass(frozen=True)
class _RefreshOutcome:
    completed: int = 0
    successful: int = 0
    failed: int = 0
    degraded: int = 0
    retries: int = 0
    published: int = 0
    blockers: int = 0


@dataclass(frozen=True)
class StatusRefreshReport:
    candidates: int
    completed: int
    successful: int
    failed: int
    degraded: int
    retries: int
    published: int
    blockers: int
    elapsed_seconds: float


def _now() -> datetime:
    return datetime.now(_TZ)


def reset_expiry_warning_cache(container_id: str) -> None:
    """在生命周期更新后清除两个预警阈值的标记。"""
    with _expiry_warning_lock:
        _expiry_warning_cache.pop(container_id, None)


def _expiry_warning_due(row: Any, now: datetime) -> bool:
    """使用快照初筛；实际通知前仍须在生命周期锁内复核。"""
    if row.deleted_at is not None:
        return False
    try:
        hours = int(row.expiration_hours)
        if hours <= 0:
            return False
        created_at = datetime.fromisoformat(row.created_at)
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=_TZ)
        remaining = created_at + timedelta(hours=hours) - now
    except (TypeError, ValueError, OverflowError):
        logger.warning("容器有效期字段非法，跳过到期预警: %s", row.container_id)
        return False
    if remaining > timedelta(hours=1):
        return False
    with _expiry_warning_lock:
        state = _expiry_warning_cache.get(row.container_id)
        if state is None or state.created_at != row.created_at or state.expiration_hours != hours:
            return True
        if remaining <= timedelta(minutes=30):
            return not state.warned_thirty_minutes
        return not (state.warned_one_hour or state.warned_thirty_minutes)


async def scan_expiry_warnings(
    service_id: Optional[str] = None,
    *,
    _candidates: Optional[list[_ExpiryWarningCandidate]] = None,
) -> list[str]:
    """为活跃容器按有效期分别安排一次 1 小时和 30 分钟预警。"""
    rows = (
        await _container_rows_for_service(service_id, active_only=True)
        if _candidates is None else _candidates
    )
    scheduled: list[str] = []
    for row in rows:
        if not _expiry_warning_due(row, _now()):
            continue
        async with _container.lifecycle_guard(row.service_id):
            async with session_scope() as session:
                current = await ContainerRepository(session).get(row.container_id)
                if (
                    current is None
                    or current.service_id != row.service_id
                    or current.deleted_at is not None
                ):
                    reset_expiry_warning_cache(row.container_id)
                    continue
                try:
                    expiration_hours = int(current.expiration_hours)
                    created_at = datetime.fromisoformat(current.created_at)
                    if created_at.tzinfo is None:
                        created_at = created_at.replace(tzinfo=_TZ)
                except (TypeError, ValueError, OverflowError):
                    logger.exception("容器有效期字段非法，跳过到期预警: %s", row.container_id)
                    continue
                if expiration_hours <= 0:
                    reset_expiry_warning_cache(row.container_id)
                    continue
                try:
                    remaining = created_at + timedelta(hours=expiration_hours) - _now()
                except OverflowError:
                    logger.warning("容器有效期字段非法，跳过到期预警: %s", row.container_id)
                    continue
                if remaining > timedelta(hours=1):
                    continue

                with _expiry_warning_lock:
                    state = _expiry_warning_cache.get(row.container_id)
                    if (
                        state is None
                        or state.created_at != current.created_at
                        or state.expiration_hours != expiration_hours
                    ):
                        state = _ExpiryWarningState(current.created_at, expiration_hours)
                        _expiry_warning_cache[row.container_id] = state
                    if remaining <= timedelta(minutes=30):
                        if state.warned_thirty_minutes:
                            continue
                        message = "沙箱服务的剩余时间不足 30 分钟，请及时保存产物！"
                    else:
                        if state.warned_one_hour or state.warned_thirty_minutes:
                            continue
                        message = "沙箱服务的剩余时间不足 1 小时，请及时保存产物！"
                    if not notify_robot(current.user_id, "沙箱续期通知", message, style=2):
                        continue
                    state.warned_one_hour = True
                    if remaining <= timedelta(minutes=30):
                        state.warned_thirty_minutes = True
                scheduled.append(current.container_id)
    return scheduled


def _scheduler_cycle_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    with _scheduler_cycle_locks_guard:
        lock = _scheduler_cycle_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _scheduler_cycle_locks[loop] = lock
    return lock


async def _run_bounded(
    items: list[_WorkItem],
    operation: Callable[[_WorkItem], Awaitable[_WorkResult]],
    *,
    label: str,
    on_error: Callable[[_WorkItem], _WorkResult],
) -> list[_WorkResult]:
    """Run independent work through a bounded queue and fixed worker pool."""
    if not items:
        return []

    worker_count = min(_SCHEDULER_WORKER_COUNT, len(items))
    queue: asyncio.Queue[tuple[int, _WorkItem] | None] = asyncio.Queue(
        maxsize=_SCHEDULER_QUEUE_CAPACITY
    )
    results: dict[int, _WorkResult] = {}

    async def worker() -> None:
        while True:
            queued_work = await queue.get()
            try:
                if queued_work is None:
                    return
                result_index, value = queued_work
                # noinspection broad-exception
                try:
                    results[result_index] = await operation(value)
                except asyncio.CancelledError:
                    current_task = asyncio.current_task()
                    if current_task is not None and current_task.cancelling():
                        raise
                    logger.warning("Scheduler %s 被取消: %s", label, value)
                    results[result_index] = on_error(value)
                except Exception:  # noqa: BLE001 One service must not stop other workers.
                    logger.exception("Scheduler %s 失败: %s", label, value)
                    results[result_index] = on_error(value)
            finally:
                queue.task_done()

    workers = [asyncio.create_task(worker()) for _ in range(worker_count)]
    try:
        for index, work_item in enumerate(items):
            await queue.put((index, work_item))
        for _ in workers:
            await queue.put(None)
        await queue.join()
        await asyncio.gather(*workers)
    except BaseException:
        for task in workers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    return [results[index] for index in range(len(items))]


async def _container_rows_for_service(
    service_id: Optional[str],
    *,
    active_only: bool,
) -> list[Any]:
    async with session_scope() as session:
        repository = ContainerRepository(session)
        if service_id is None:
            return (
                await repository.list_active()
                if active_only
                else await repository.list_all()
            )
        row = await repository.get_by_service_id(service_id)
        if row is None or (active_only and row.deleted_at is not None):
            return []
        return [row]


async def _cycle_candidates() -> dict[str, _ExpiryWarningCandidate]:
    rows = await _container_rows_for_service(None, active_only=False)
    return {
        row.service_id: _ExpiryWarningCandidate(
            service_id=row.service_id,
            container_id=row.container_id,
            created_at=row.created_at,
            expiration_hours=row.expiration_hours,
            deleted_at=row.deleted_at,
        )
        for row in rows
    }


# ---------------------------------------------------------------------------
# T7.2 业务过期检查（独立；可被管理 API 调用）
# ---------------------------------------------------------------------------
async def expire_containers(service_id: Optional[str] = None) -> list[str]:
    """检查到期容器；OpenCode 活跃会话或运行任务均可触发续期。

    失败容器和续期次数耗尽的容器沿用现有删除流程。上游鉴权失败或不可用时执行业务删除；
    响应格式非法时延后处理，不将其误判为空会话列表。OpenCode 查询未命中时再检查任务信号。
    """
    expired: list[str] = []
    renewed: list[str] = []

    # 只收集候选 ID；每个候选在生命周期锁内用新事务重新读取。
    rows = await _container_rows_for_service(service_id, active_only=True)
    candidate_ids = [row.container_id for row in rows]

    for container_id in candidate_ids:
        try:
            candidate = await _container.get_expired_renewal_candidate(container_id)
            if candidate is None:
                if await _container.business_delete_if_expired(container_id):
                    expired.append(container_id)
                continue

            session_counts: Optional[SessionCounts] = None
            session_error: Optional[Exception] = None
            try:
                counts = await get_session_counts(
                    candidate.service_id,
                    expected_container_id=candidate.container_id,
                )
            except ContainerNotFoundError:
                continue
            except Exception as exc:  # noqa: BLE001 Try the independent task signal as well.
                session_error = exc
            else:
                session_counts = counts

            if session_counts is not None and (
                session_counts.busy > 0 or session_counts.retry > 0
            ):
                if await _renew_and_notify(
                    candidate,
                    "当前沙箱会话尚未结束，已被保护性自动续期",
                ):
                    renewed.append(container_id)
                continue

            if await _task_is_running(candidate):
                if await _renew_and_notify(
                    candidate,
                    "当前沙箱跑批尚未结束，已被保护性自动续期",
                ):
                    renewed.append(container_id)
                continue

            if (
                candidate.gitee_url.strip()
                and candidate.gitee_user.strip()
                and candidate.gitee_repository.strip()
            ):
                try:
                    has_uncommitted_or_unpushed_changes = (
                        await _container.get_opensandbox_client().has_uncommitted_or_unpushed_changes(
                            candidate.container_id,
                            candidate.gitee_repository,
                        )
                    )
                except Exception as exc:  # noqa: BLE001 Git 信号独立检查，失败时按未命中处理。
                    logger.warning(
                        "Git 未提交或未推送状态查询失败，跳过 Git 续期信号: %s [%s]",
                        candidate.service_id,
                        type(exc).__name__,
                    )
                    has_uncommitted_or_unpushed_changes = False
                if has_uncommitted_or_unpushed_changes:
                    if await _renew_and_notify(
                        candidate,
                        "当前沙箱的代码尚未推送至码云，已被保护性自动续期",
                    ):
                        renewed.append(container_id)
                    continue

            if isinstance(session_error, (TestAgentAuthFailedError, TestAgentUnavailableError)):
                logger.warning(
                    "OpenCode 会话查询失败，按到期策略业务删除: %s [%s]",
                    candidate.service_id,
                    session_error.code,
                )
                if await _container.business_delete_if_expired(container_id):
                    expired.append(container_id)
                continue
            if isinstance(session_error, TestAgentInvalidResponseError):
                logger.error(
                    "OpenCode 会话响应非法，延期处理到期容器: %s [%s]",
                    candidate.service_id,
                    session_error.code,
                )
                continue
            if session_error is not None:
                raise session_error

            if await _container.business_delete_if_expired(container_id):
                expired.append(container_id)
        except OpenSandboxError as exc:
            # OpenSandbox 适配层已记录底层原因；这里不再重复打印 traceback。
            logger.error("业务删除处理失败: %s: %s", container_id, exc)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "业务删除处理失败: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )
    if expired:
        logger.info("业务删除检查: 业务删除 %d 个", len(expired))
    if renewed:
        logger.info("自动续期: 延长 %d 个容器", len(renewed))
    return expired


async def _renew_and_notify(
    candidate: _container.RenewalCandidate,
    message: str,
) -> bool:
    """仅在受保护的续期更新成功提交后发送通知。"""
    if not await _container.auto_renew_expired_container(candidate):
        return False
    from infra.zh_robot import notify

    notify(candidate.user_id, "沙箱续期通知", message, style=1)
    return True


async def _task_is_running(candidate: _container.RenewalCandidate) -> bool:
    """Check the task-running endpoint on the candidate's current container."""
    try:
        endpoint = await _container.get_opensandbox_client().get_endpoint(
            candidate.container_id,
            3000,
        )
        endpoint_url = getattr(endpoint, "endpoint", None)
        headers = getattr(endpoint, "headers", None)
        if not isinstance(endpoint_url, str) or not endpoint_url.strip():
            return False
        if not isinstance(headers, dict):
            return False

        if "://" not in endpoint_url:
            # noinspection HttpUrlsUsage
            endpoint_url = f"http://{endpoint_url}"
        original = urlsplit(endpoint_url)
        if original.scheme not in {"http", "https"} or not original.netloc:
            return False
        endpoint_url = rewrite_loopback_endpoint(endpoint_url)
        if "://" not in endpoint_url:
            endpoint_url = f"{original.scheme}://{endpoint_url}"
        parsed = urlsplit(endpoint_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.hostname is None
            or parsed.username is not None
            or parsed.password is not None
        ):
            return False
        task_url = urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                f"{parsed.path.rstrip('/')}/task/running",
                parsed.query,
                "",
            )
        )
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(_TASK_RUNNING_TIMEOUT_SECONDS),
            follow_redirects=False,
        ) as client:
            response = await client.get(task_url, headers=headers)
        if response.status_code != 200:
            return False
        payload = response.json()
        return isinstance(payload, dict) and payload.get("running") is True
    except Exception as exc:  # noqa: BLE001 Task probing is best effort.
        logger.debug(
            "任务运行状态探测失败: %s (%s)",
            candidate.service_id,
            type(exc).__name__,
        )
        return False


async def delete_failed_containers(service_id: Optional[str] = None) -> list[str]:
    """Business-delete active Git-failed containers after fifteen minutes of age."""
    if not await get_delete_failed_container():
        return []

    async with session_scope() as session:
        repository = ContainerRepository(session)
        if service_id is None:
            rows = await repository.list_active()
        else:
            row = await repository.get_by_service_id(service_id)
            rows = [row] if row is not None and row.deleted_at is None else []
        candidates = [
            (row.container_id, row.service_id, row.created_at)
            for row in rows
            if isinstance(row.git_fin_status, str)
            and row.git_fin_status.startswith("failed_")
        ]

    deleted: list[str] = []
    for container_id, service_id, created_at in candidates:
        try:
            created = datetime.fromisoformat(created_at)
            if created.tzinfo is None:
                created = created.replace(tzinfo=_TZ)
            if created + timedelta(minutes=15) > _now():
                continue
            if await _container.business_delete_failed_container(
                service_id,
                expected_created_at=created_at,
            ):
                deleted.append(container_id)
        except (TypeError, ValueError):
            logger.exception("容器创建时间字段非法，跳过失败容器: %s", container_id)
        except OpenSandboxError as exc:
            logger.error("失败容器业务删除失败: %s: %s", container_id, exc)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "失败容器业务删除失败: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )
    if deleted:
        logger.info("失败容器检查: 业务删除 %d 个", len(deleted))
    return deleted


# ---------------------------------------------------------------------------
# T7.3 保留期检查（独立；物理删除前二次核对 deleted_at 防与管理 API 恢复竞争）
# ---------------------------------------------------------------------------
async def _retry_pending_remote_delete(
    container_id: str,
) -> None:
    """重试持久化的远端删除意图；失败时保留意图供下一轮重试。"""
    client = _container.get_opensandbox_client()
    try:
        await client.delete(container_id)
    except SandboxNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "重试删除业务删除后端失败 %s: %s: %s",
            container_id,
            type(exc).__name__,
            exc,
        )
        return
    async with session_scope() as session:
        await ContainerRepository(session).clear_stop_intent(container_id)


async def purge_containers(service_id: Optional[str] = None) -> list[str]:
    """业务删除期间重试远端 Delete，保留期到期后清理卷和数据库记录。

    - `retention_hours <= 0` 时远端仍删除，但数据库记录和卷不自动清理。
    - 物理删除前在事务内二次核对 `deleted_at`（若已被管理 API 恢复/清除则跳过），
      远端删除和卷操作期间不持有数据库事务；同服务生命周期锁与最终事务复核保护恢复竞争。
    - 保留期内后端缺失不得提前清理本地记录或卷。
    - 返回本次物理删除的容器 ID 列表。
    """
    retention_hours = settings.container_retention_hours
    purged: list[str] = []

    # Only collect stable service/container identities; re-read under each service lock.
    async with session_scope() as session:
        repository = ContainerRepository(session)
        if service_id is None:
            rows = await repository.list_all()
        else:
            row = await repository.get_by_service_id(service_id)
            rows = [row] if row is not None else []
        candidates = [
            (row.service_id, row.container_id)
            for row in rows
            if row.deleted_at is not None
        ]

    for service_id, container_id in candidates:
        async with _container.lifecycle_guard(service_id):
            async with session_scope() as session:
                # 新 Session 避免复用首轮扫描的 identity map 快照。
                current = await ContainerRepository(session).get(container_id)
                if current is None or current.service_id != service_id:
                    continue
                if current.deleted_at is None:
                    continue
                purge_due = False
                retry_pending = False
                if retention_hours > 0:
                    try:
                        deadline = datetime.fromisoformat(current.deleted_at) + timedelta(
                            hours=retention_hours
                        )
                        purge_due = deadline <= _now()
                    except (TypeError, ValueError):
                        logger.exception("物理保留时间字段非法，保留本地记录: %s", container_id)

                if not purge_due:
                    retry_pending = current.stop_at is not None
                else:
                    is_failed = (
                        isinstance(current.git_fin_status, str)
                        and current.git_fin_status.startswith("failed_")
                    )
                    if current.expiration_hours == 0 and not is_failed:
                        # Finish a persisted Delete intent but retain this record forever.
                        retry_pending = current.stop_at is not None
                        purge_due = False
                    else:
                        user_id = current.user_id
                        file_share_key = current.file_share_key

            if retry_pending:
                # A prior business delete may have been interrupted after persisting
                # intent. Do not hold a database transaction during the remote call.
                await _retry_pending_remote_delete(container_id)
                continue
            if not purge_due:
                continue

            # At retention expiry, remote absence is idempotent success and the
            # service volume/record may be removed. No DB transaction spans I/O.
            client = _container.get_opensandbox_client()
            try:
                await client.delete(container_id)
            except SandboxNotFoundError:
                pass
            except OpenSandboxError as exc:
                logger.error("物理删除失败 %s: %s", container_id, exc)
                continue
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "物理删除失败 %s: %s: %s",
                    container_id,
                    type(exc).__name__,
                    exc,
                )
                continue
            await _container.cleanup_volume_for_container(
                user_id,
                service_id,
                file_share_key,
            )
            async with session_scope() as session:
                repo = ContainerRepository(session)
                latest = await repo.get(container_id)
                if (
                    latest is None
                    or latest.service_id != service_id
                    or latest.deleted_at is None
                ):
                    continue
                await repo.delete(container_id)
            _discard_cached_status(container_id)
            purged.append(container_id)
    if purged:
        logger.info("物理删除检查: 物理删除 %d 个", len(purged))
    return purged


# ---------------------------------------------------------------------------
# T7.4 运行状态刷新（独立；写内存缓存，供管理 API 展示）
# ---------------------------------------------------------------------------
def _unknown_runtime_snapshot(
    git_fin_status: Optional[str],
    previous: Optional[CachedRuntimeStatus],
) -> CachedRuntimeStatus:
    return CachedRuntimeStatus(
        status=resolve_container_status(git_fin_status, ContainerStatus.UNKNOWN),
        endpoint=previous.endpoint if previous else None,
        api_url=previous.api_url if previous else None,
        started_at=previous.started_at if previous else None,
        cpu_usage=previous.cpu_usage if previous else None,
        memory_usage=previous.memory_usage if previous else None,
        git_fin_status=get_public_git_fin_status(git_fin_status),
        runtime_status=ContainerStatus.UNKNOWN,
        metrics_sampled_at=previous.metrics_sampled_at if previous else None,
        novnc_url=previous.novnc_url if previous else None,
        status_sampled_at=None,
        endpoint_sampled_at=previous.endpoint_sampled_at if previous else None,
        backend_state_available=False,
    )


async def refresh_status_cache(*, startup: bool = False) -> StatusRefreshReport:
    """刷新全部活跃容器的运行状态到进程内缓存；清理已不存在容器的缓存项。

    状态映射（v4 §8.3）：Running → `running`；Paused/Terminated 及兼容退出态 →
    `stopped`；Failed → `failed`；Pending/Pausing/Resuming/Stopping 等过渡态 →
    `pending`；不可达 → `unknown`；活跃 sandbox 意外消失时标记为业务删除；运行态指标按
    30 秒周期采样，并保留最近一次成功结果。
    单个容器刷新失败不会中断本轮，最终日志会单独统计状态/端点失败数量。
    """
    started_at = time.monotonic()
    async with session_scope() as session:
        rows = await ContainerRepository(session).list_active()
    versions_before_refresh = {
        row.container_id: runtime_cache.version(row.container_id)
        for row in rows
    }
    previous_runtimes = {
        row.container_id: runtime_cache.get_runtime(row.container_id)
        for row in rows
    }
    batch_statuses: Optional[dict[str, SandboxStatus]] = None
    batch_status_sampled_at: Optional[float] = None
    if rows:
        try:
            batch_statuses, batch_status_sampled_at = (
                await _container.list_runtime_statuses()
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "批量状态刷新失败: %s: %s",
                type(exc).__name__,
                exc,
            )
    else:
        batch_statuses = {}
        batch_status_sampled_at = time.monotonic()

    async def refresh_one(runtime_row: Any) -> _RefreshOutcome:
        cache_version = versions_before_refresh[runtime_row.container_id]
        previous_runtime = previous_runtimes[runtime_row.container_id]
        # 首轮扫描后重新确认记录仍活跃，并与同服务生命周期操作串行化；否则旧快照
        # 可能在业务删除后继续访问远端，甚至把已删除记录重新写入状态缓存。
        async with _container.lifecycle_guard(runtime_row.service_id):
            async with session_scope() as runtime_session:
                current = await ContainerRepository(runtime_session).get(
                    runtime_row.container_id
                )
            if (
                current is None
                or current.service_id != runtime_row.service_id
                or current.deleted_at is not None
            ):
                return _RefreshOutcome(completed=1)
            if (
                current.stop_at is None
                and runtime_cache.version(runtime_row.container_id) != cache_version
            ):
                return _RefreshOutcome(completed=1)
            current_git_fin_status = getattr(current, "git_fin_status", None)
            runtime: Optional[CachedRuntimeStatus]
            status_batch_failed = batch_statuses is None and current.stop_at is None
            endpoint_failed = False
            failed_endpoint_fields: frozenset[str] = frozenset()
            row_published_count = 0
            status_success = False
            operation_failed = False
            endpoint_backoff_active = runtime_cache.retry_after(
                runtime_row.container_id,
                "endpoint",
            ) > 0

            if current.stop_at is not None:
                try:
                    await _container.get_opensandbox_client().delete(runtime_row.container_id)
                    runtime, missing, failed = (
                        CachedRuntimeStatus(
                            status=ContainerStatus.STOPPED,
                            runtime_status=ContainerStatus.STOPPED,
                            status_sampled_at=time.monotonic(),
                        ),
                        False,
                        False,
                    )
                    status_success = True
                except SandboxNotFoundError:
                    runtime, missing, failed = (
                        CachedRuntimeStatus(
                            status=ContainerStatus.STOPPED,
                            runtime_status=ContainerStatus.STOPPED,
                            status_sampled_at=time.monotonic(),
                        ),
                        False,
                        False,
                    )
                    status_success = True
                except Exception as row_exc:  # noqa: BLE001
                    logger.error(
                        "重试停止容器失败: %s: %s: %s",
                        runtime_row.container_id,
                        type(row_exc).__name__,
                        row_exc,
                    )
                    runtime, missing, failed = (
                        previous_runtime
                        or CachedRuntimeStatus(
                            status=ContainerStatus.UNKNOWN,
                            runtime_status=ContainerStatus.UNKNOWN,
                        ),
                        False,
                        True,
                    )
                    operation_failed = True
                    runtime_cache.record_failure(runtime_row.container_id, "status")
            elif batch_statuses is None:
                runtime = (
                    _unknown_runtime_snapshot(current_git_fin_status, previous_runtime)
                    if startup
                    else previous_runtime
                )
                missing, failed = False, True
                operation_failed = True
                runtime_cache.record_failure(runtime_row.container_id, "status")
            else:
                batch_status = batch_statuses.get(runtime_row.container_id)
                if batch_status is None:
                    try:
                        if batch_status_sampled_at is None:
                            raise RuntimeError("批量状态采样时间不可用")
                        batch_status, item_sampled_at = await _container.get_status_for_list_omission(
                            runtime_row.container_id,
                            batch_status_sampled_at,
                            cache_version,
                        )
                    except SandboxNotFoundError:
                        runtime, missing, failed = None, True, False
                    except Exception as row_exc:  # noqa: BLE001
                        logger.warning(
                            "批量状态缺项补查失败: %s: %s",
                            runtime_row.container_id,
                            row_exc,
                        )
                        runtime = (
                            _unknown_runtime_snapshot(current_git_fin_status, previous_runtime)
                            if startup
                            else previous_runtime
                        )
                        missing, failed = False, True
                        status_batch_failed = True
                        operation_failed = True
                        runtime_cache.record_failure(runtime_row.container_id, "status")
                    else:
                        try:
                            runtime, missing, failed, failed_endpoint_fields = await _fetch_runtime_status(
                                runtime_row.service_id,
                                runtime_row.container_id,
                                current.container_type,
                                previous_runtime=previous_runtime,
                                status_override=batch_status,
                                status_sampled_at=item_sampled_at,
                                expected_version=cache_version,
                                clear_failed_endpoints=startup,
                            )
                            endpoint_failed = failed
                            status_success = True
                        except Exception as row_exc:  # noqa: BLE001
                            logger.error("单容器状态刷新失败: %s: %s", runtime_row.container_id, row_exc)
                            runtime = previous_runtime or _unknown_runtime_snapshot(current_git_fin_status, None)
                            missing, failed = False, True
                            operation_failed = True
                else:
                    runtime_cache.record_success(runtime_row.container_id, "status")
                    try:
                        runtime, missing, failed, failed_endpoint_fields = await _fetch_runtime_status(
                            runtime_row.service_id,
                            runtime_row.container_id,
                            current.container_type,
                            previous_runtime=previous_runtime,
                            status_override=batch_status,
                            status_sampled_at=batch_status_sampled_at,
                            expected_version=cache_version,
                            clear_failed_endpoints=startup,
                        )
                        endpoint_failed = failed
                        status_success = True
                    except Exception as row_exc:  # noqa: BLE001
                        # 单个容器异常不得中断本轮刷新；保留已有快照并统计失败数。
                        logger.error(
                            "单容器状态刷新失败: %s: %s: %s",
                            runtime_row.container_id,
                            type(row_exc).__name__,
                            row_exc,
                        )
                        runtime = (
                            previous_runtime
                            or _unknown_runtime_snapshot(current_git_fin_status, None)
                        )
                        missing, failed = False, True
                        endpoint_failed = True
                        if startup:
                            failed_endpoint_fields = frozenset(
                                {"endpoint", "api_url", "novnc_url"}
                            )
                        operation_failed = True
                        runtime_cache.record_failure(runtime_row.container_id, "endpoint")

            if runtime is not None and not missing and (not status_batch_failed or startup):
                resolved_status = resolve_container_status(
                    current_git_fin_status,
                    runtime.status,
                )
                updated_runtime = CachedRuntimeStatus(
                    status=resolved_status,
                    endpoint=runtime.endpoint,
                    api_url=runtime.api_url,
                    started_at=runtime.started_at,
                    git_fin_status=get_public_git_fin_status(current_git_fin_status),
                    cpu_usage=runtime.cpu_usage,
                    memory_usage=runtime.memory_usage,
                    runtime_status=runtime.runtime_status,
                    metrics_sampled_at=runtime.metrics_sampled_at,
                    novnc_url=runtime.novnc_url,
                    status_sampled_at=runtime.status_sampled_at,
                    endpoint_sampled_at=runtime.endpoint_sampled_at,
                    backend_state_available=runtime.backend_state_available,
                )
                if runtime_cache.publish_runtime(
                    runtime_row.container_id,
                    updated_runtime,
                    cache_version,
                    failed_endpoint_fields=failed_endpoint_fields,
                ):
                    row_published_count += 1
                    if endpoint_failed:
                        runtime_cache.record_failure(runtime_row.container_id, "endpoint")
                    elif not endpoint_backoff_active:
                        runtime_cache.record_success(runtime_row.container_id, "endpoint")
            if current.stop_at is not None and status_success:
                runtime_cache.record_success(runtime_row.container_id, "status")
            elif batch_statuses is not None and not missing and status_success:
                runtime_cache.record_success(runtime_row.container_id, "status")
        if missing:
            # noinspection broad-exception
            try:
                await _container.mark_missing_container_business_deleted(
                    runtime_row.container_id,
                    expected_version=cache_version,
                    expected_service_id=runtime_row.service_id,
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "远端容器不存在，标记业务删除失败: %s", runtime_row.container_id
                )
            # The helper invalidates the cache only after a successful, guarded
            # business deletion. A stale result must not discard a newer state.
            return _RefreshOutcome(completed=1, successful=1)

        metrics_failed = runtime_cache.retry_after(runtime_row.container_id, "metrics") > 0
        status_retry = runtime_cache.retry_after(runtime_row.container_id, "status") > 0
        endpoint_retry = runtime_cache.retry_after(runtime_row.container_id, "endpoint") > 0
        failed_count = int(operation_failed or not status_success)
        failed_count += int(endpoint_failed) + int(metrics_failed)
        degraded = int(operation_failed or not status_success or endpoint_failed or metrics_failed)
        retries = int(status_retry) + int(endpoint_retry) + int(metrics_failed)
        return _RefreshOutcome(
            completed=1,
            successful=int(status_success),
            failed=failed_count,
            degraded=degraded,
            retries=retries,
            published=row_published_count,
        )

    refresh_results = await _run_bounded(
        rows,
        refresh_one,
        label="状态刷新",
        on_error=lambda _: _RefreshOutcome(
            completed=1,
            failed=1,
            degraded=1,
            retries=1,
            blockers=int(startup),
        ),
    )
    report = StatusRefreshReport(
        candidates=len(rows),
        completed=sum(result.completed for result in refresh_results),
        successful=sum(result.successful for result in refresh_results),
        failed=sum(result.failed for result in refresh_results),
        degraded=sum(result.degraded for result in refresh_results),
        retries=sum(result.retries for result in refresh_results),
        published=sum(result.published for result in refresh_results),
        blockers=sum(result.blockers for result in refresh_results),
        elapsed_seconds=time.monotonic() - started_at,
    )
    # Snapshot cache versions before reading active IDs. If a lifecycle action
    # changes a cache after this point, the stale-ID sweep must leave it alone.
    versions_before_prune = runtime_cache.version_snapshot()
    async with session_scope() as session:
        latest_active_ids = {
            row.container_id
            for row in await ContainerRepository(session).list_active()
        }
    stale = runtime_cache.prune(latest_active_ids, versions_before_prune)
    if startup:
        logger.info(
            "启动运行数据刷新: candidates=%d completed=%d successful=%d failed=%d "
            "degraded=%d retries=%d published=%d blockers=%d elapsed_ms=%.1f",
            report.candidates,
            report.completed,
            report.successful,
            report.failed,
            report.degraded,
            report.retries,
            report.published,
            report.blockers,
            report.elapsed_seconds * 1000,
        )
    elif rows or stale:
        logger.info(
            "状态刷新: 候选 %d，完成 %d，成功 %d，失败 %d，降级 %d，重试 %d，"
            "更新 %d，清理 %d 个失效项",
            report.candidates,
            report.completed,
            report.successful,
            report.failed,
            report.degraded,
            report.retries,
            report.published,
            len(stale),
        )
    if startup and report.blockers:
        raise RuntimeError("startup SQLite refresh failed")
    return report


async def _fetch_status(container_id: str) -> tuple[ContainerStatus, bool]:
    """获取并映射状态；第二个返回值表示远端容器是否确认不存在。"""
    status, missing, _, _ = await _fetch_status_details(container_id)
    return status, missing


async def _fetch_status_details(
    container_id: str,
) -> tuple[ContainerStatus, bool, Optional[str], bool]:
    """获取状态、远端缺失标记、启动时间及本次请求失败标记。"""
    # noinspection broad-exception
    try:
        status = await _container.get_opensandbox_client().get_status(container_id)
    except SandboxNotFoundError:
        return ContainerStatus.STOPPED, True, None, False
    except OpenSandboxError as exc:
        # 适配层已记录底层连接/请求错误，避免 Scheduler 再输出完整堆栈。
        logger.error("状态刷新失败: %s: %s", container_id, exc)
        return ContainerStatus.UNKNOWN, False, None, True
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "状态刷新失败: %s: %s: %s",
            container_id,
            type(exc).__name__,
            exc,
        )
        return ContainerStatus.UNKNOWN, False, None, True
    return map_runtime_state(status.state), False, status.transitioned_at, False


async def _fetch_runtime_status(
    service_id: str,
    container_id: str,
    container_type: str = "testagent_cloud",
    *,
    previous_runtime: Optional[CachedRuntimeStatus] = None,
    status_override: SandboxStatus,
    status_sampled_at: Optional[float] = None,
    expected_version: int,
    clear_failed_endpoints: bool = False,
) -> tuple[Optional[CachedRuntimeStatus], bool, bool, frozenset[str]]:
    """Refresh status, expired endpoints, and due metrics independently."""
    sampled_at = time.monotonic()
    runtime_status = map_runtime_state(status_override.state)
    metrics_due = (
        previous_runtime is None
        or previous_runtime.runtime_status is not ContainerStatus.RUNNING
        or previous_runtime.metrics_sampled_at is None
        or sampled_at - previous_runtime.metrics_sampled_at
        >= settings.metrics_refresh_interval_seconds
    ) and runtime_cache.retry_after(container_id, "metrics") == 0
    endpoints_due = (
        previous_runtime is None
        or previous_runtime.endpoint_sampled_at is None
        or sampled_at - previous_runtime.endpoint_sampled_at >= ENDPOINT_TTL_SECONDS
    )
    if runtime_cache.retry_after(container_id, "endpoint") > 0:
        endpoints_due = False

    def status_only_runtime() -> CachedRuntimeStatus:
        return CachedRuntimeStatus(
            status=runtime_status,
            runtime_status=runtime_status,
            endpoint=previous_runtime.endpoint if previous_runtime else None,
            api_url=previous_runtime.api_url if previous_runtime else None,
            started_at=status_override.transitioned_at,
            cpu_usage=previous_runtime.cpu_usage if previous_runtime else None,
            memory_usage=previous_runtime.memory_usage if previous_runtime else None,
            metrics_sampled_at=(
                previous_runtime.metrics_sampled_at if previous_runtime else None
            ),
            novnc_url=previous_runtime.novnc_url if previous_runtime else None,
            status_sampled_at=(
                status_sampled_at
                if status_sampled_at is not None
                else sampled_at
            ),
            endpoint_sampled_at=(
                previous_runtime.endpoint_sampled_at if previous_runtime else None
            ),
            backend_state_available=True,
        )

    try:
        snapshot = await _container.fetch_coalesced_runtime_snapshot(
            service_id,
            container_id,
            container_type,
            include_endpoints=endpoints_due,
            status_override=status_override,
            expected_version=expected_version,
        )
    except SandboxNotFoundError:
        return None, True, False, frozenset()
    except OpenSandboxError as exc:
        logger.error("状态刷新失败: %s: %s", container_id, exc)
        failed_fields = (
            frozenset({"endpoint", "api_url", "novnc_url"})
            if clear_failed_endpoints
            else frozenset()
        )
        return status_only_runtime(), False, True, failed_fields
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "状态刷新失败: %s: %s: %s",
            container_id,
            type(exc).__name__,
            exc,
        )
        failed_fields = (
            frozenset({"endpoint", "api_url", "novnc_url"})
            if clear_failed_endpoints
            else frozenset()
        )
        return status_only_runtime(), False, True, failed_fields

    metrics: Optional[SandboxMetrics] = None
    metrics_attempted = metrics_due and runtime_status is ContainerStatus.RUNNING
    if metrics_attempted:
        async def fetch_metrics() -> Optional[SandboxMetrics]:
            async with runtime_cache.status_refresh_semaphore():
                return await _container.get_opensandbox_client().get_metrics(container_id)

        try:
            metrics = await runtime_cache.run_singleflight(
                (
                    settings.deployment_env,
                    container_id,
                    "metrics",
                    expected_version,
                ),
                fetch_metrics,
            )
        except SandboxNotFoundError:
            return None, True, False, frozenset()
        except Exception as exc:  # noqa: BLE001 Metrics remain optional runtime data.
            runtime_cache.record_failure(container_id, "metrics")
            logger.debug(
                "状态刷新获取指标失败（忽略）: %s: %s: %s",
                container_id,
                type(exc).__name__,
                exc,
            )
        else:
            if isinstance(metrics, SandboxMetrics):
                runtime_cache.record_success(container_id, "metrics")
            else:
                runtime_cache.record_failure(container_id, "metrics")

    failed = False
    failed_endpoint_fields: set[str] = set()
    ssh_port = Constants.CONTAINER_SSH_PORT.value
    endpoint = previous_runtime.endpoint if previous_runtime else None
    endpoint_sampled_at = (
        previous_runtime.endpoint_sampled_at if previous_runtime else None
    )
    ssh_error = snapshot.endpoint_errors.get(ssh_port)
    if isinstance(ssh_error, SandboxNotFoundError):
        return None, True, False, frozenset()
    if endpoints_due:
        if ssh_error is not None:
            logger.error("状态刷新获取端点失败: %s: %s", container_id, ssh_error)
            failed = True
            if clear_failed_endpoints:
                endpoint = None
                endpoint_sampled_at = None
                failed_endpoint_fields.add("endpoint")
        else:
            ssh_endpoint = snapshot.endpoints.get(ssh_port)
            endpoint = ssh_endpoint.endpoint if ssh_endpoint is not None else None

    api_url = (
        previous_runtime.api_url
        if previous_runtime and runtime_status is ContainerStatus.RUNNING
        else None
    )
    api_error: Optional[Exception] = None
    if runtime_status is ContainerStatus.RUNNING:
        api_port = Constants.CONTAINER_TSCODE_API_PORT.value
        api_error = snapshot.endpoint_errors.get(api_port)
        if isinstance(api_error, SandboxNotFoundError):
            return None, True, False, frozenset()
        if endpoints_due:
            api_endpoint = snapshot.endpoints.get(api_port)
            if api_error is None:
                api_url = (
                    api_endpoint.endpoint or None
                    if api_endpoint is not None
                    else None
                )
            else:
                failed = True
                if clear_failed_endpoints:
                    api_url = None
                    failed_endpoint_fields.add("api_url")

    novnc_url = previous_runtime.novnc_url if previous_runtime else None
    if endpoints_due:
        novnc_error = snapshot.endpoint_errors.get(_container.NOVNC_PORT)
        if novnc_error is not None and clear_failed_endpoints:
            novnc_url = None
            failed = True
            failed_endpoint_fields.add("novnc_url")
        else:
            novnc_endpoint = snapshot.endpoints.get(_container.NOVNC_PORT)
            novnc_url = _container.build_novnc_url(
                novnc_endpoint.endpoint if novnc_endpoint is not None else None
            )
        if not failed and api_error is None:
            endpoint_sampled_at = sampled_at

    cpu_usage: Optional[float]
    memory_usage: Optional[float]
    if metrics_attempted and isinstance(metrics, SandboxMetrics):
        cpu_usage = metrics.cpu_usage
        memory_usage = metrics.memory_usage
    elif runtime_status is ContainerStatus.RUNNING:
        cpu_usage = previous_runtime.cpu_usage if previous_runtime else None
        memory_usage = previous_runtime.memory_usage if previous_runtime else None
    else:
        cpu_usage = None
        memory_usage = None
    metrics_sampled_at = (
        sampled_at
        if metrics_attempted and isinstance(metrics, SandboxMetrics)
        else (
            previous_runtime.metrics_sampled_at
            if runtime_status is ContainerStatus.RUNNING and previous_runtime
            else None
        )
    )

    return (
        CachedRuntimeStatus(
            status=runtime_status,
            runtime_status=runtime_status,
            endpoint=endpoint,
            api_url=api_url,
            started_at=status_override.transitioned_at,
            cpu_usage=cpu_usage,
            memory_usage=memory_usage,
            metrics_sampled_at=metrics_sampled_at,
            novnc_url=novnc_url,
            status_sampled_at=(
                status_sampled_at if status_sampled_at is not None else sampled_at
            ),
            endpoint_sampled_at=endpoint_sampled_at,
        ),
        False,
        failed,
        frozenset(failed_endpoint_fields),
    )


def get_cached_status(container_id: str) -> Optional[ContainerStatus]:
    """读取进程内缓存的状态（管理 API 展示用）；无缓存返回 None。"""
    return runtime_cache.get_status(container_id)


def get_cached_runtime(container_id: str) -> Optional[CachedRuntimeStatus]:
    """读取管理 API 使用的运行时快照；无缓存返回 None。"""
    return runtime_cache.get_runtime(container_id)


def all_cached_statuses() -> dict[str, ContainerStatus]:
    """返回全部缓存状态快照（管理 API 展示用）。"""
    return runtime_cache.all_statuses()


def _discard_cached_status(container_id: str) -> None:
    runtime_cache.discard(container_id)


def discard_container_status(container_id: str) -> None:
    """Remove cached runtime data after backend ID replacement or deletion."""
    _discard_cached_status(container_id)
    reset_expiry_warning_cache(container_id)


def mark_container_stop_requested(container_id: str) -> None:
    """Publish a transition while a durable Stop/Delete request is in progress."""
    _mark_container_transition_requested(container_id, ContainerStatus.STOPPED)


def mark_container_stopped(container_id: str) -> None:
    """Publish confirmed absence after a successful physical Stop."""
    runtime_cache.mark_stopped(container_id)


def mark_container_start_requested(container_id: str) -> None:
    """Publish a safe transition state after a successful remote Start request."""
    _mark_container_transition_requested(container_id, ContainerStatus.RUNNING)


def _mark_container_transition_requested(
    container_id: str,
    target: ContainerStatus,
) -> None:
    runtime_cache.mark_transition_requested(container_id, target)


# ---------------------------------------------------------------------------
# T7.5 补偿
# ---------------------------------------------------------------------------
async def compensate(*, startup: bool = False) -> list[str]:
    """进程启动后补齐生命周期状态，不执行孤儿容器清理。

    幂等：扫描范围排除已完成动作，不重复触发业务删除/物理删除。
    """
    done = await _run_cycle(startup=startup)
    if done:
        logger.info("补偿完成：处理 %d 项", len(done))
    return done


async def run_cycle() -> list[str]:
    """Run one periodic lifecycle and status reconciliation cycle."""
    return await _run_cycle()


async def _run_cycle(*, startup: bool = False) -> list[str]:
    async with _scheduler_cycle_lock():
        # noinspection broad-exception
        try:
            candidates = await _cycle_candidates()
        except Exception:  # noqa: BLE001
            logger.exception("Scheduler 候选扫描失败")
            if startup:
                raise
            candidates = {}

        async def process_service(
            service_id: str,
        ) -> tuple[list[str], list[str], list[str]]:
            async def run_step(
                name: str,
                operation: Callable[[], Awaitable[object]],
            ) -> object:
                # noinspection broad-exception
                try:
                    return await operation()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 Keep failures isolated to this service.
                    logger.exception("Scheduler 服务步骤失败: %s [%s]", name, service_id)
                    return None

            await run_step(
                "Token 补齐",
                lambda: fill_missing_api_tokens(service_id),
            )
            candidate = candidates[service_id]
            if _expiry_warning_due(candidate, _now()):
                await run_step(
                    "到期预警检查",
                    lambda: scan_expiry_warnings(service_id, _candidates=[candidate]),
                )
            expired = await run_step(
                "到期检查",
                lambda: expire_containers(service_id),
            )
            failed = await run_step(
                "失败容器检查",
                lambda: delete_failed_containers(service_id),
            )
            purged = await run_step(
                "保留期清理",
                lambda: purge_containers(service_id),
            )
            return (
                expired if isinstance(expired, list) else [],
                failed if isinstance(failed, list) else [],
                purged if isinstance(purged, list) else [],
            )

        results = await _run_bounded(
            list(candidates),
            process_service,
            label="服务生命周期",
            on_error=lambda _: ([], [], []),
        )

        # Preserve the public result's phase ordering regardless of worker completion order.
        done = [
            container_id
            for phase in range(3)
            for result in results
            for container_id in result[phase]
            if isinstance(container_id, str)
        ]
        # noinspection broad-exception
        try:
            # The global barrier preserves cleanup-before-status-refresh semantics.
            if startup:
                await refresh_status_cache(startup=True)
            else:
                await refresh_status_cache()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Scheduler 步骤失败: refresh_status_cache")
            if startup:
                raise
        return done


# ---------------------------------------------------------------------------
# T7.1 定时循环
# ---------------------------------------------------------------------------
async def run_loop(*, startup_already_compensated: bool = False) -> None:
    """单实例后台循环：启动补偿并周期执行生命周期和状态刷新。

    周期：`TA_SS_SCHEDULER_POLL_INTERVAL_SECONDS`（v4 §13.1）。
    """
    if not startup_already_compensated:
        # noinspection broad-exception
        try:
            await compensate()
        except Exception:  # noqa: BLE001
            logger.exception("启动后初次调度失败")
    interval = settings.scheduler_poll_interval_seconds
    while True:
        await asyncio.sleep(interval)
        await run_cycle()


async def _run_waiting_queue_item(item: WaitingQueueItem) -> None:
    """执行一个已领取的队列请求；结束时只按自身服务 ID 移除队列项。"""
    cancelled = False
    # noinspection broad-exception
    try:
        params = _container.create_params_from_queue_payload(
            item.payload,
            item.explicit_fields,
        )
        await _container.create_container(params, service_id=item.service_id)
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception:  # noqa: BLE001
        logger.exception(
            "创建等待队列请求失败并移除: user_id=%s service_id=%s",
            item.user_id,
            item.service_id,
        )
    finally:
        if not cancelled:
            waiting_queue.remove(item.service_id)


async def _dispatch_waiting_queue_head(tasks: set[asyncio.Task[None]]) -> None:
    """检查队首，并在满足调度条件时启动创建任务。"""
    from application.maintenance import check_maintenance

    item = waiting_queue.peek()
    if item is not None and item.processing:
        if waiting_queue.expire_processing_head():
            logger.warning(
                "创建等待队列处理中请求超时移除（创建调用不取消）: service_id=%s",
                item.service_id,
            )
        return
    if item is None:
        return

    maintenance = await check_maintenance(item.user_id, "user_create")
    if maintenance is not None or not await _container.has_global_creation_capacity():
        return
    claimed = waiting_queue.claim_head(item.service_id)
    if claimed is None:
        return
    task = asyncio.create_task(
        _run_waiting_queue_item(claimed),
        name=f"waiting-create-{claimed.service_id}",
    )
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def run_waiting_queue_loop() -> None:
    """独立调度循环，每五秒检查一次严格 FIFO 队首。"""
    tasks: set[asyncio.Task[None]] = set()
    try:
        while True:
            # noinspection broad-exception
            try:
                await _dispatch_waiting_queue_head(tasks)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 瞬时读取故障不得导致队首被移除。
                logger.exception("处理创建等待队列队首失败，将在下一周期重试")
            await asyncio.sleep(5)
    finally:
        for task in tuple(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
