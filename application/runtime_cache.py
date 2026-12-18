"""In-process runtime snapshots and refresh coordination."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, Optional, TypeVar, cast

from config import Constants
from domain.models import ContainerStatus
from infra.opensandbox.types import SandboxStatus

__all__ = [
    "CachedRuntimeStatus",
    "ENDPOINT_TTL_SECONDS",
    "RuntimeCache",
    "STATUS_TTL_SECONDS",
    "runtime_cache",
]

STATUS_TTL_SECONDS = 10.0
ENDPOINT_TTL_SECONDS = 5 * 60.0

_T = TypeVar("_T")


@dataclass(frozen=True)
class CachedRuntimeStatus:
    """Runtime data kept separately from durable container records."""

    status: ContainerStatus
    endpoint: Optional[str] = None
    api_url: Optional[str] = None
    started_at: Optional[str] = None
    cpu_usage: Optional[float] = None
    memory_usage: Optional[float] = None
    git_fin_status: str = "pending"
    runtime_status: Optional[ContainerStatus] = None
    metrics_sampled_at: Optional[float] = None
    novnc_url: Optional[str] = None
    status_sampled_at: Optional[float] = None
    endpoint_sampled_at: Optional[float] = None
    backend_state_available: bool = True


class RuntimeCache:
    """Thread-safe snapshots plus event-loop-local refresh coordination."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._statuses: dict[str, ContainerStatus] = {}
        self._runtimes: dict[str, CachedRuntimeStatus] = {}
        self._versions: dict[str, int] = {}
        self._transition_targets: dict[str, tuple[int, ContainerStatus]] = {}
        self._refresh_tasks: dict[tuple[str, str, str, int], asyncio.Task[Any]] = {}
        self._failures: dict[tuple[str, str], tuple[int, float]] = {}
        self._status_lists: dict[
            str,
            tuple[float, dict[str, SandboxStatus], int],
        ] = {}
        self._status_list_fallbacks: dict[
            tuple[str, int, str, int], tuple[SandboxStatus, float]
        ] = {}
        self._generation = 0
        self._semaphore_loop: Optional[asyncio.AbstractEventLoop] = None
        self._status_semaphore: Optional[asyncio.Semaphore] = None

    def get_status(self, container_id: str) -> Optional[ContainerStatus]:
        with self._lock:
            return self._statuses.get(container_id)

    def get_runtime(self, container_id: str) -> Optional[CachedRuntimeStatus]:
        with self._lock:
            return self._runtimes.get(container_id)

    def all_statuses(self) -> dict[str, ContainerStatus]:
        with self._lock:
            return dict(self._statuses)

    def cached_container_ids(self) -> set[str]:
        with self._lock:
            return set(self._statuses) | set(self._runtimes)

    def version(self, container_id: str) -> int:
        with self._lock:
            return self._versions.get(container_id, 0)

    def version_snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._versions)

    def status_list_generation(self) -> int:
        with self._lock:
            return self._generation

    def get_status_list(
        self,
        scope: str,
        *,
        max_age_seconds: float = STATUS_TTL_SECONDS,
    ) -> Optional[tuple[dict[str, SandboxStatus], float]]:
        with self._lock:
            snapshot = self._status_lists.get(scope)
            if snapshot is None or snapshot[2] != self._generation:
                return None
            sampled_at, statuses, _ = snapshot
            if time.monotonic() - sampled_at >= max_age_seconds:
                return None
            return dict(statuses), sampled_at

    def store_status_list(
        self,
        scope: str,
        statuses: dict[str, SandboxStatus],
        expected_generation: int,
        sampled_at: float,
    ) -> bool:
        with self._lock:
            if self._generation != expected_generation:
                return False
            self._status_lists[scope] = (
                sampled_at,
                dict(statuses),
                expected_generation,
            )
            self._status_list_fallbacks = {
                key: value
                for key, value in self._status_list_fallbacks.items()
                if key[0] != scope
            }
            return True

    def get_status_list_fallback(
        self,
        scope: str,
        sampled_at: float,
        container_id: str,
        expected_version: int,
    ) -> Optional[tuple[SandboxStatus, float]]:
        with self._lock:
            return self._status_list_fallbacks.get(
                (scope, int(sampled_at * 1_000_000), container_id, expected_version)
            )

    def store_status_list_fallback(
        self,
        scope: str,
        sampled_at: float,
        container_id: str,
        expected_version: int,
        status: SandboxStatus,
        status_sampled_at: float,
    ) -> None:
        with self._lock:
            if self._versions.get(container_id, 0) != expected_version:
                return
            self._status_list_fallbacks[
                (scope, int(sampled_at * 1_000_000), container_id, expected_version)
            ] = (status, status_sampled_at)

    def publish_runtime(
        self,
        container_id: str,
        runtime: CachedRuntimeStatus,
        expected_version: int,
        *,
        failed_endpoint_fields: frozenset[str] = frozenset(),
    ) -> bool:
        """Publish only if no lifecycle action invalidated the fetched result."""
        with self._lock:
            current_version = self._versions.get(container_id, 0)
            if current_version != expected_version:
                return False

            should_publish = True
            degraded_status = (
                not runtime.backend_state_available
                and runtime.status_sampled_at is None
            )
            transition = self._transition_targets.get(container_id)
            if transition is not None and transition[0] == current_version:
                target = transition[1]
                if (
                    target is ContainerStatus.STOPPED
                    and runtime.status is ContainerStatus.RUNNING
                ):
                    should_publish = False
                if (
                    target is ContainerStatus.RUNNING
                    and runtime.status is ContainerStatus.STOPPED
                ):
                    should_publish = False
                if should_publish and (
                    runtime.status is target
                    or runtime.status is ContainerStatus.FAILED
                ):
                    self._transition_targets.pop(container_id, None)

            if should_publish:
                if failed_endpoint_fields:
                    runtime = replace(
                        runtime,
                        endpoint=(
                            None if "endpoint" in failed_endpoint_fields else runtime.endpoint
                        ),
                        api_url=None if "api_url" in failed_endpoint_fields else runtime.api_url,
                        novnc_url=(
                            None
                            if "novnc_url" in failed_endpoint_fields
                            else runtime.novnc_url
                        ),
                        endpoint_sampled_at=None,
                    )
                current = self._runtimes.get(container_id)
                if current is not None:
                    status_is_newer = degraded_status or (
                        runtime.status_sampled_at is not None
                        and (
                            current.status_sampled_at is None
                            or runtime.status_sampled_at >= current.status_sampled_at
                        )
                    )
                    endpoint_is_newer = bool(failed_endpoint_fields) or (
                        runtime.endpoint_sampled_at is not None
                        and (
                            current.endpoint_sampled_at is None
                            or runtime.endpoint_sampled_at
                            >= current.endpoint_sampled_at
                        )
                    )
                    metrics_is_newer = (
                        runtime.metrics_sampled_at is not None
                        and (
                            current.metrics_sampled_at is None
                            or runtime.metrics_sampled_at >= current.metrics_sampled_at
                        )
                    )
                    runtime = replace(
                        runtime,
                        status=(runtime.status if status_is_newer else current.status),
                        runtime_status=(
                            runtime.runtime_status
                            if status_is_newer
                            else current.runtime_status
                        ),
                        started_at=(
                            runtime.started_at if status_is_newer else current.started_at
                        ),
                        status_sampled_at=(
                            runtime.status_sampled_at
                            if status_is_newer
                            else current.status_sampled_at
                        ),
                        backend_state_available=(
                            runtime.backend_state_available
                            if status_is_newer
                            else current.backend_state_available
                        ),
                        endpoint=(
                            None
                            if "endpoint" in failed_endpoint_fields
                            else (runtime.endpoint if endpoint_is_newer else current.endpoint)
                        ),
                        api_url=(
                            None
                            if "api_url" in failed_endpoint_fields
                            else (runtime.api_url if endpoint_is_newer else current.api_url)
                        ),
                        novnc_url=(
                            None
                            if "novnc_url" in failed_endpoint_fields
                            else (runtime.novnc_url if endpoint_is_newer else current.novnc_url)
                        ),
                        endpoint_sampled_at=(
                            None
                            if failed_endpoint_fields
                            else runtime.endpoint_sampled_at
                            if endpoint_is_newer
                            else current.endpoint_sampled_at
                        ),
                        cpu_usage=(
                            current.cpu_usage
                            if degraded_status
                            else None
                            if status_is_newer
                            and runtime.runtime_status is not ContainerStatus.RUNNING
                            else (
                                runtime.cpu_usage
                                if metrics_is_newer
                                else current.cpu_usage
                            )
                        ),
                        memory_usage=(
                            current.memory_usage
                            if degraded_status
                            else None
                            if status_is_newer
                            and runtime.runtime_status is not ContainerStatus.RUNNING
                            else (
                                runtime.memory_usage
                                if metrics_is_newer
                                else current.memory_usage
                            )
                        ),
                        metrics_sampled_at=(
                            current.metrics_sampled_at
                            if degraded_status
                            else None
                            if status_is_newer
                            and runtime.runtime_status is not ContainerStatus.RUNNING
                            else (
                                runtime.metrics_sampled_at
                                if metrics_is_newer
                                else current.metrics_sampled_at
                            )
                        ),
                        git_fin_status=(
                            runtime.git_fin_status if status_is_newer else current.git_fin_status
                        ),
                    )
                self._statuses[container_id] = runtime.status
                self._runtimes[container_id] = runtime
            return should_publish

    def prune(
        self,
        active_ids: set[str],
        versions_before_scan: dict[str, int],
    ) -> list[str]:
        """Drop stale entries unless a lifecycle action changed them mid-scan."""
        with self._lock:
            stale = [
                container_id
                for container_id in self._statuses.keys() | self._runtimes.keys()
                if container_id not in active_ids
                and self._versions.get(container_id, 0)
                == versions_before_scan.get(container_id, 0)
            ]
            for container_id in stale:
                self._versions[container_id] = self._versions.get(container_id, 0) + 1
                self._transition_targets.pop(container_id, None)
                self._statuses.pop(container_id, None)
                self._runtimes.pop(container_id, None)
                self._clear_failures_locked(container_id)
            if stale:
                self._invalidate_status_lists_locked()
            return stale

    def discard(self, container_id: str) -> None:
        with self._lock:
            self._versions[container_id] = self._versions.get(container_id, 0) + 1
            self._transition_targets.pop(container_id, None)
            self._statuses.pop(container_id, None)
            self._runtimes.pop(container_id, None)
            self._clear_failures_locked(container_id)
            self._invalidate_status_lists_locked()

    def restore_runtime(self, container_id: str, runtime: CachedRuntimeStatus) -> None:
        """Seed validated startup data without restoring transient coordination state."""
        with self._lock:
            self._versions[container_id] = self._versions.get(container_id, 0) + 1
            self._transition_targets.pop(container_id, None)
            self._statuses[container_id] = runtime.status
            self._runtimes[container_id] = runtime
            self._clear_failures_locked(container_id)
            self._invalidate_status_lists_locked()

    def mark_stopped(self, container_id: str) -> None:
        with self._lock:
            self._versions[container_id] = self._versions.get(container_id, 0) + 1
            self._transition_targets.pop(container_id, None)
            stopped = CachedRuntimeStatus(
                status=ContainerStatus.STOPPED,
                runtime_status=ContainerStatus.STOPPED,
                status_sampled_at=time.monotonic(),
                backend_state_available=True,
            )
            self._statuses[container_id] = ContainerStatus.STOPPED
            self._runtimes[container_id] = stopped
            self._clear_failures_locked(container_id)
            self._invalidate_status_lists_locked()

    def mark_transition_requested(
        self,
        container_id: str,
        target: ContainerStatus,
    ) -> None:
        with self._lock:
            version = self._versions.get(container_id, 0) + 1
            self._versions[container_id] = version
            self._transition_targets[container_id] = (version, target)
            pending = CachedRuntimeStatus(
                status=ContainerStatus.PENDING,
                runtime_status=ContainerStatus.PENDING,
                status_sampled_at=time.monotonic(),
                backend_state_available=False,
            )
            self._statuses[container_id] = ContainerStatus.PENDING
            self._runtimes[container_id] = pending
            self._clear_failures_locked(container_id)
            self._invalidate_status_lists_locked()

    async def run_singleflight(
        self,
        key: tuple[str, str, str, int],
        factory: Callable[[], Awaitable[_T]],
    ) -> _T:
        """Merge overlapping refreshes for the same backend and data category."""
        task = self.schedule_singleflight(key, factory)
        return await asyncio.shield(task)

    async def cancel_pending_refreshes(self) -> None:
        """Cancel read-only upstream refreshes before application resources close."""
        with self._lock:
            tasks = list(self._refresh_tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def schedule_singleflight(
        self,
        key: tuple[str, str, str, int],
        factory: Callable[[], Awaitable[_T]],
        *,
        on_error: Optional[Callable[[BaseException], None]] = None,
    ) -> asyncio.Task[_T]:
        """Start one background refresh and return its shared task."""
        with self._lock:
            task = self._refresh_tasks.get(key)
            if task is None or task.done():
                async def run_factory() -> _T:
                    return await factory()

                task = asyncio.create_task(run_factory())
                self._refresh_tasks[key] = task

                def remove_completed(completed: asyncio.Task[Any]) -> None:
                    self._remove_task(key, completed)

                task.add_done_callback(remove_completed)
                if on_error is not None:
                    error_callback = on_error

                    def report_error(completed: asyncio.Task[Any]) -> None:
                        self._report_task_error(completed, error_callback)

                    task.add_done_callback(report_error)
        return cast(asyncio.Task[_T], task)

    def status_refresh_semaphore(self) -> asyncio.Semaphore:
        """Return one concurrency budget for all OpenSandbox status refreshes."""
        loop = asyncio.get_running_loop()
        with self._lock:
            semaphore = self._status_semaphore
            if semaphore is None or self._semaphore_loop is not loop:
                self._semaphore_loop = loop
                semaphore = asyncio.Semaphore(
                    Constants.OPENSANDBOX_STATUS_REFRESH_CONCURRENCY.value
                )
                self._status_semaphore = semaphore
            return semaphore

    def retry_after(self, container_id: str, category: str) -> float:
        with self._lock:
            failure = self._failures.get((container_id, category))
            return max(0.0, failure[1] - time.monotonic()) if failure else 0.0

    def record_failure(self, container_id: str, category: str) -> float:
        with self._lock:
            key = (container_id, category)
            failures = self._failures.get(key, (0, 0.0))[0] + 1
            delay = min(60.0, 5.0 * (2 ** min(failures - 1, 4)))
            self._failures[key] = (failures, time.monotonic() + delay)
            return delay

    def record_success(self, container_id: str, category: str) -> None:
        with self._lock:
            self._failures.pop((container_id, category), None)

    def _remove_task(
        self,
        key: tuple[str, str, str, int],
        completed: asyncio.Task[Any],
    ) -> None:
        with self._lock:
            if self._refresh_tasks.get(key) is completed:
                self._refresh_tasks.pop(key, None)

    @staticmethod
    def _report_task_error(
        task: asyncio.Task[Any],
        on_error: Callable[[BaseException], None],
    ) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            on_error(error)

    def _clear_failures_locked(self, container_id: str) -> None:
        stale = [key for key in self._failures if key[0] == container_id]
        for key in stale:
            self._failures.pop(key, None)

    def _invalidate_status_lists_locked(self) -> None:
        self._generation += 1
        self._status_lists.clear()
        self._status_list_fallbacks.clear()


runtime_cache = RuntimeCache()
