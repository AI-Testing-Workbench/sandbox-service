"""显式提交容器创建请求使用的单进程 FIFO 排队队列。"""

from __future__ import annotations

import copy
import json
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Optional

from config import settings
from domain.models import ContainerType


__all__ = [
    "WaitingQueue",
    "WaitingQueueError",
    "WaitingQueueItem",
    "waiting_queue",
]


_PROCESSING_TIMEOUT_SECONDS = 5 * 60
_MAX_ITEM_PAYLOAD_BYTES = 128 * 1024
_CREATE_PAYLOAD_TYPES: dict[str, tuple[type, ...]] = {
    "user_id": (str,),
    "source_service_id": (str,),
    "skip_git": (bool,),
    "enable_testagent_auto_start": (bool,),
    "explicit_fields": (list, tuple),
    "image": (str, type(None)),
    "gitee_user": (str, type(None)),
    "gitee_repository": (str, type(None)),
    "gitee_branch": (str, type(None)),
    "gitee_url": (str, type(None)),
    "authorize_general_account": (bool, type(None)),
    "expiration_hours": (int, type(None)),
    "cpu": (int, float, type(None)),
    "memory": (int, type(None)),
    "cpu_r": (int, float, type(None)),
    "memory_r": (int, type(None)),
    "container_type": (str,),
    "auto_test_id": (str, type(None)),
    "source_business_id": (str, type(None)),
    "task_type": (int, type(None)),
    "from_param_admin_flag": (bool,),
}
_EXPLICIT_CREATE_FIELDS = set(_CREATE_PAYLOAD_TYPES) | {"from_", "type"}


class WaitingQueueError(Exception):
    """排队队列容量或请求状态错误，供 REST 接口映射为业务错误。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class WaitingQueueItem:
    user_id: str
    service_id: str
    payload: dict[str, Any]
    explicit_fields: tuple[str, ...]
    processing: bool = False
    processing_started_at: Optional[float] = None


class WaitingQueue:
    """使用同一把锁保护容量检查、入队和队列状态变更。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: list[WaitingQueueItem] = []

    def enqueue(
        self,
        user_id: str,
        service_id: str,
        payload: dict[str, Any],
        explicit_fields: tuple[str, ...],
    ) -> WaitingQueueItem:
        encoded_payload = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(encoded_payload) > _MAX_ITEM_PAYLOAD_BYTES:
            raise WaitingQueueError("invalid_argument", "排队队列创建参数过大")
        with self._lock:
            if any(item.service_id == service_id for item in self._items):
                raise WaitingQueueError("conflict", "排队队列中此服务 ID 已存在")
            if len(self._items) >= settings.waiting_queue_limit:
                raise WaitingQueueError("waiting_queue_full", "排队队列已达上限")
            if sum(item.user_id == user_id for item in self._items) >= settings.waiting_queue_user_limit:
                raise WaitingQueueError(
                    "waiting_queue_user_full",
                    "用户的排队队列已达上限",
                )
            item = WaitingQueueItem(
                user_id=user_id,
                service_id=service_id,
                payload=copy.deepcopy(payload),
                explicit_fields=tuple(explicit_fields),
            )
            self._items.append(item)
            return item

    def list_all(self) -> list[WaitingQueueItem]:
        with self._lock:
            return [copy.deepcopy(item) for item in self._items]

    def list_user(self, user_id: str) -> list[tuple[WaitingQueueItem, int]]:
        with self._lock:
            result: list[tuple[WaitingQueueItem, int]] = []
            for index, item in enumerate(self._items):
                if item.user_id == user_id:
                    result.append((copy.deepcopy(item), index))
            return result

    def cancel_user(self, user_id: str, max_count: int) -> int:
        with self._lock:
            deleted = 0
            retained: list[WaitingQueueItem] = []
            for item in self._items:
                if (
                    deleted < max_count
                    and item.user_id == user_id
                    and not item.processing
                ):
                    deleted += 1
                else:
                    retained.append(item)
            self._items = retained
            return deleted

    def cancel_waiting_user(self, user_id: str) -> int:
        with self._lock:
            before = len(self._items)
            self._items = [
                item
                for item in self._items
                if item.user_id != user_id or item.processing
            ]
            return before - len(self._items)

    def get(self, service_id: str) -> Optional[WaitingQueueItem]:
        with self._lock:
            for item in self._items:
                if item.service_id == service_id:
                    return copy.deepcopy(item)
            return None

    def peek(self) -> Optional[WaitingQueueItem]:
        with self._lock:
            return copy.deepcopy(self._items[0]) if self._items else None

    def claim_head(self, service_id: str) -> Optional[WaitingQueueItem]:
        with self._lock:
            if not self._items:
                return None
            item = self._items[0]
            if item.service_id != service_id or item.processing:
                return None
            claimed = replace(
                item,
                processing=True,
                processing_started_at=time.monotonic(),
            )
            self._items[0] = claimed
            return copy.deepcopy(claimed)

    def remove(self, service_id: str) -> bool:
        with self._lock:
            for index, item in enumerate(self._items):
                if item.service_id == service_id:
                    del self._items[index]
                    return True
            return False

    def cancel_one(self, service_id: str) -> str:
        """原子取消请求，返回 deleted、not_found 或 processing。"""
        with self._lock:
            for index, item in enumerate(self._items):
                if item.service_id != service_id:
                    continue
                if item.processing:
                    return "processing"
                del self._items[index]
                return "deleted"
        return "not_found"

    def expire_processing_head(self, *, now: Optional[float] = None) -> bool:
        current = time.monotonic() if now is None else now
        with self._lock:
            if not self._items:
                return False
            item = self._items[0]
            started_at = item.processing_started_at
            if (
                not item.processing
                or started_at is None
                or current - started_at <= _PROCESSING_TIMEOUT_SECONDS
            ):
                return False
            del self._items[0]
            return True

    def export_snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "user_id": item.user_id,
                    "service_id": item.service_id,
                    "payload": copy.deepcopy(item.payload),
                    "explicit_fields": list(item.explicit_fields),
                    "processing": item.processing,
                }
                for item in self._items
            ]

    def restore_snapshot(self, value: object) -> int:
        """恢复有效队列项；重启后处理中计时从当前时间重新开始。"""
        if not isinstance(value, list):
            return 0
        restored: list[WaitingQueueItem] = []
        seen: set[str] = set()
        for raw in value:
            if not isinstance(raw, dict) or not {
                "user_id",
                "service_id",
                "payload",
                "explicit_fields",
                "processing",
            }.issubset(raw):
                continue
            user_id = raw["user_id"]
            service_id = raw["service_id"]
            payload = raw["payload"]
            explicit_fields = raw["explicit_fields"]
            processing = raw["processing"]
            if (
                not isinstance(user_id, str)
                or not user_id
                or not isinstance(service_id, str)
                or not service_id
                or service_id in seen
                or not isinstance(payload, dict)
                or not isinstance(explicit_fields, list)
                or not all(isinstance(field, str) for field in explicit_fields)
                or len(set(explicit_fields)) != len(explicit_fields)
                or type(processing) is not bool
            ):
                continue
            # 只保留当前创建参数字段；旧快照中的扩展字段不影响恢复。
            safe_payload = {key: value for key, value in payload.items() if key in _CREATE_PAYLOAD_TYPES}
            if any(
                not isinstance(key, str)
                or (key in _CREATE_PAYLOAD_TYPES and type(value) not in _CREATE_PAYLOAD_TYPES[key])
                for key, value in payload.items()
            ):
                continue
            if safe_payload.get("user_id") != user_id:
                continue
            if (
                not user_id.strip()
                or not service_id.strip()
                or safe_payload.get("from_param_admin_flag", False) is not False
                or any(safe_payload.get(key) is not None for key in (
                    "image", "expiration_hours", "cpu", "memory", "cpu_r", "memory_r"
                ))
            ):
                continue
            if safe_payload.get("container_type") not in {item.value for item in ContainerType}:
                continue
            if not set(explicit_fields).issubset(_EXPLICIT_CREATE_FIELDS):
                continue
            try:
                encoded_payload = json.dumps(
                    safe_payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            except (TypeError, ValueError):
                continue
            if len(encoded_payload) > _MAX_ITEM_PAYLOAD_BYTES:
                continue
            seen.add(service_id)
            restored.append(
                WaitingQueueItem(
                    user_id=user_id,
                    service_id=service_id,
                    payload=copy.deepcopy(safe_payload),
                    explicit_fields=tuple(explicit_fields),
                    processing=processing,
                    processing_started_at=time.monotonic() if processing else None,
                )
            )
        with self._lock:
            self._items = restored
        return len(restored)


waiting_queue = WaitingQueue()
