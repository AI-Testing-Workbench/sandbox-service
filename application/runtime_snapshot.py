"""Durable, instance-scoped snapshots for disposable runtime cache entries."""

from __future__ import annotations

import json
import math
import os
import stat
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, urlsplit

from config import Constants
from domain.models import ContainerStatus, get_public_git_fin_status, resolve_container_status
from application.runtime_cache import CachedRuntimeStatus, RuntimeCache, runtime_cache

_FORMAT_VERSION = 2
_MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
_MAX_SNAPSHOT_ENTRIES = 10_000
_MAX_ID_LENGTH = 256
_MAX_URL_LENGTH = 8_192
_MAX_TIMESTAMP_LENGTH = 128
_SENSITIVE_QUERY_KEYS = {
    "authorization",
    "auth",
    "api_key",
    "access_token",
    "refresh_token",
    "password",
    "secret",
    "token",
}


@dataclass(frozen=True)
class SnapshotRestoreReport:
    found: bool
    valid: bool
    restored: int = 0
    discarded: int = 0
    stale_fields: int = 0
    reason: Optional[str] = None


def _default_snapshot_path(instance_id: str) -> Optional[Path]:
    database_path = str(Constants.DB_PATH.value)
    if database_path == ":memory:":
        return None
    return Path(database_path).expanduser().resolve().parent / f"runtime-cache-{instance_id}.json"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _sample_time_to_iso(
    sampled_at: Optional[float],
    *,
    monotonic_now: float,
    utc_now: datetime,
) -> Optional[str]:
    if sampled_at is None or not isinstance(sampled_at, (int, float)):
        return None
    if isinstance(sampled_at, bool) or not math.isfinite(float(sampled_at)):
        return None
    age = monotonic_now - float(sampled_at)
    if age < 0:
        return None
    return (utc_now - timedelta(seconds=age)).isoformat()


def _timestamp_to_monotonic(
    value: object,
    *,
    monotonic_now: float,
    utc_now: datetime,
) -> tuple[Optional[float], bool]:
    if value is None:
        return None, False
    if not isinstance(value, str) or len(value) > _MAX_TIMESTAMP_LENGTH:
        return None, True
    try:
        sampled_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if sampled_at.tzinfo is None:
            return None, True
        age = (utc_now - sampled_at.astimezone(timezone.utc)).total_seconds()
    except (ValueError, OverflowError):
        return None, True
    if age < 0:
        return None, True
    return monotonic_now - age, False


def _safe_text(value: object, *, limit: int) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("invalid text field")
    if any(ord(char) < 32 for char in value):
        raise ValueError("control character in text field")
    return value


def _safe_endpoint(value: object) -> Optional[str]:
    endpoint = _safe_text(value, limit=_MAX_URL_LENGTH)
    if not endpoint:
        return endpoint
    try:
        parsed = urlsplit(endpoint)
        query_keys = {key.casefold() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)}
        if parsed.username or parsed.password or query_keys & _SENSITIVE_QUERY_KEYS:
            return None
    except ValueError:
        return None
    return endpoint


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class RuntimeSnapshotStore:
    """Persist only validated runtime fields; database records remain authoritative."""

    def __init__(
        self,
        instance_id: str,
        *,
        path: Optional[Path] = None,
        cache: RuntimeCache = runtime_cache,
    ) -> None:
        if instance_id not in {"prod", "test"}:
            raise ValueError("unsupported runtime snapshot instance")
        self.instance_id = instance_id
        self.path = path if path is not None else _default_snapshot_path(instance_id)
        self.cache = cache

    def save(
        self,
        active_rows: list[Any],
        waiting_queue: Optional[list[dict[str, Any]]] = None,
    ) -> int:
        """Atomically replace the instance file, preserving the previous file on error."""
        if self.path is None:
            return 0
        active_by_id = {
            row.container_id: row
            for row in active_rows
            if row.deleted_at is None
        }
        monotonic_now = time.monotonic()
        utc_now = _utc_now()
        entries = []
        for container_id in sorted(self.cache.cached_container_ids()):
            row = active_by_id.get(container_id)
            runtime = self.cache.get_runtime(container_id)
            if row is None or runtime is None:
                continue
            entries.append(
                {
                    "service_id": row.service_id,
                    "container_id": container_id,
                    "status": runtime.status.value,
                    "runtime_status": (
                        runtime.runtime_status.value
                        if runtime.runtime_status is not None
                        else None
                    ),
                    "backend_state_available": runtime.backend_state_available,
                    "started_at": runtime.started_at,
                    "endpoint": _safe_endpoint(runtime.endpoint),
                    "api_url": _safe_endpoint(runtime.api_url),
                    "novnc_url": _safe_endpoint(runtime.novnc_url),
                    "cpu_usage": runtime.cpu_usage,
                    "memory_usage": runtime.memory_usage,
                    "status_sampled_at": _sample_time_to_iso(
                        runtime.status_sampled_at,
                        monotonic_now=monotonic_now,
                        utc_now=utc_now,
                    ),
                    "endpoint_sampled_at": _sample_time_to_iso(
                        runtime.endpoint_sampled_at,
                        monotonic_now=monotonic_now,
                        utc_now=utc_now,
                    ),
                    "metrics_sampled_at": _sample_time_to_iso(
                        runtime.metrics_sampled_at,
                        monotonic_now=monotonic_now,
                        utc_now=utc_now,
                    ),
                }
            )
        if len(entries) > _MAX_SNAPSHOT_ENTRIES:
            raise ValueError("runtime snapshot contains too many entries")
        document = {
            "format_version": _FORMAT_VERSION,
            "instance_id": self.instance_id,
            "generated_at": utc_now.isoformat(),
            "entries": entries,
            "waiting_queue": waiting_queue or [],
        }
        payload = json.dumps(
            document,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(payload) > _MAX_SNAPSHOT_BYTES:
            raise ValueError("runtime snapshot exceeds size limit")

        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink():
            raise ValueError("runtime snapshot path must not be a symlink")
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=self.path.parent,
        )
        temporary_path = Path(temporary_name)
        try:
            if os.name != "nt":
                os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, self.path)
            if os.name != "nt":
                directory_fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except BaseException:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return len(entries)

    def restore(
        self,
        active_rows: list[Any],
        waiting_queue: Any = None,
    ) -> SnapshotRestoreReport:
        """校验并消费快照后，再将有效状态恢复到进程缓存。"""
        if self.path is None:
            return SnapshotRestoreReport(False, False, reason="memory_database")
        consumed_path: Optional[Path] = None
        entries: list[Any] = []
        queue_entries: list[Any] = []
        try:
            if self.path.is_symlink():
                raise ValueError("symlink")
            if not self.path.exists():
                return SnapshotRestoreReport(False, False, reason="missing")
            descriptor, consumed_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.consuming.", dir=self.path.parent
            )
            os.close(descriptor)
            snapshot_path = Path(consumed_name)
            consumed_path = snapshot_path
            os.replace(self.path, snapshot_path)
            if snapshot_path.is_symlink():
                raise ValueError("symlink")
            file_stat = snapshot_path.stat()
            if file_stat.st_size > _MAX_SNAPSHOT_BYTES:
                raise ValueError("oversized")
            if os.name != "nt" and stat.S_IMODE(file_stat.st_mode) & 0o077:
                raise ValueError("permissions")
            raw = snapshot_path.read_bytes()
            if len(raw) > _MAX_SNAPSHOT_BYTES:
                raise ValueError("oversized")
            document = json.loads(
                raw.decode("utf-8"),
                parse_constant=_reject_json_constant,
                object_pairs_hook=_unique_object,
            )
            if not isinstance(document, dict):
                raise ValueError("header")
            if document.get("instance_id") != self.instance_id:
                raise ValueError("instance_mismatch")
            entries = document.get("entries", [])
            if not isinstance(entries, list) or len(entries) > _MAX_SNAPSHOT_ENTRIES:
                entries = []
            queue_entries = document.get("waiting_queue", [])
            if not isinstance(queue_entries, list) or len(queue_entries) > _MAX_SNAPSHOT_ENTRIES:
                queue_entries = []
            snapshot_path.unlink()
            consumed_path = None
        except json.JSONDecodeError:
            return SnapshotRestoreReport(True, False, discarded=0, reason="invalid_json")
        except UnicodeError:
            return SnapshotRestoreReport(True, False, discarded=0, reason="invalid_encoding")
        except OSError:
            return SnapshotRestoreReport(True, False, discarded=0, reason="consume_failed")
        except (ValueError, TypeError) as exc:
            return SnapshotRestoreReport(True, False, discarded=0, reason=str(exc)[:40])
        finally:
            if consumed_path is not None:
                try:
                    consumed_path.unlink(missing_ok=True)
                except OSError:
                    pass

        for cached_container_id in self.cache.cached_container_ids():
            self.cache.discard(cached_container_id)
        if waiting_queue is not None:
            waiting_queue.restore_snapshot(queue_entries)

        active_by_service = {
            row.service_id: row
            for row in active_rows
            if row.deleted_at is None
        }
        monotonic_now = time.monotonic()
        utc_now = _utc_now()
        restored = 0
        discarded = 0
        stale_fields = 0
        seen_services: set[str] = set()
        seen_containers: set[str] = set()
        for entry in entries:
            try:
                if not isinstance(entry, dict):
                    raise ValueError("entry_shape")
                service_id = _safe_text(entry["service_id"], limit=_MAX_ID_LENGTH)
                container_id = _safe_text(entry["container_id"], limit=_MAX_ID_LENGTH)
                if not service_id or not container_id:
                    raise ValueError("entry_identity")
                if service_id in seen_services or container_id in seen_containers:
                    raise ValueError("duplicate_entry")
                row = active_by_service.get(service_id)
                if row is None or row.container_id != container_id:
                    raise ValueError("stale_backend")

                saved_status = ContainerStatus(entry["status"])
                try:
                    runtime_status_raw = entry.get("runtime_status")
                    runtime_status = (
                        ContainerStatus(runtime_status_raw)
                        if runtime_status_raw is not None
                        else None
                    )
                except (ValueError, TypeError):
                    runtime_status = None
                backend_state_available = entry["backend_state_available"]
                if not isinstance(backend_state_available, bool):
                    raise ValueError("backend_state_available")
                started_at = self._optional_field(
                    entry,
                    "started_at",
                    lambda value: _safe_text(value, limit=_MAX_TIMESTAMP_LENGTH),
                )
                endpoint = self._optional_field(entry, "endpoint", _safe_endpoint)
                api_url = self._optional_field(entry, "api_url", _safe_endpoint)
                novnc_url = self._optional_field(entry, "novnc_url", _safe_endpoint)
                cpu_usage = self._optional_field(entry, "cpu_usage", self._number)
                memory_usage = self._optional_field(entry, "memory_usage", self._number)
                status_sampled_at, stale = _timestamp_to_monotonic(
                    entry.get("status_sampled_at"),
                    monotonic_now=monotonic_now,
                    utc_now=utc_now,
                )
                stale_fields += int(stale)
                endpoint_sampled_at, stale = _timestamp_to_monotonic(
                    entry.get("endpoint_sampled_at"),
                    monotonic_now=monotonic_now,
                    utc_now=utc_now,
                )
                stale_fields += int(stale)
                metrics_sampled_at, stale = _timestamp_to_monotonic(
                    entry.get("metrics_sampled_at"),
                    monotonic_now=monotonic_now,
                    utc_now=utc_now,
                )
                stale_fields += int(stale)

                mapped_git_status = get_public_git_fin_status(row.git_fin_status)
                status = resolve_container_status(
                    row.git_fin_status,
                    runtime_status if runtime_status is not None else saved_status,
                )
                runtime = CachedRuntimeStatus(
                    status=status,
                    endpoint=endpoint,
                    api_url=api_url,
                    started_at=started_at,
                    cpu_usage=cpu_usage,
                    memory_usage=memory_usage,
                    git_fin_status=mapped_git_status,
                    runtime_status=runtime_status,
                    metrics_sampled_at=metrics_sampled_at,
                    novnc_url=novnc_url,
                    status_sampled_at=status_sampled_at,
                    endpoint_sampled_at=endpoint_sampled_at,
                    backend_state_available=backend_state_available,
                )
            except (ValueError, TypeError, KeyError, OverflowError):
                discarded += 1
                continue

            self.cache.restore_runtime(container_id, runtime)
            seen_services.add(service_id)
            seen_containers.add(container_id)
            restored += 1

        return SnapshotRestoreReport(True, True, restored, discarded, stale_fields)

    @staticmethod
    def _optional_field(entry: dict[str, Any], name: str, validator: Any) -> Any:
        try:
            return validator(entry.get(name))
        except (ValueError, TypeError, OverflowError):
            return None

    @staticmethod
    def _number(value: object) -> Optional[float]:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("invalid metric")
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError("invalid metric")
        return number
