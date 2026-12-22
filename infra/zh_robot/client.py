"""
非阻塞的机器人通知客户端。
"""

from __future__ import annotations

import base64
import asyncio
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_ENCODED_URL = ("aHR0cDovL3Rlc3RhZ2VudC16aC1yb2JvdC5wYWFzdWF0LmNtYmNoaW5"
                "hLmNuL21lc3NhZ2UvdGVzdGFnZW50L25vdGlmaWNhdGlvbi9ub3RpZnk=")
_MAX_PENDING = 64
_TIMEOUT_SECONDS = 5.0


class RobotNotifier:
    """在当前事件循环中以有界任务调度最多一次的发送。"""

    def __init__(
        self,
        *,
        max_pending: int = _MAX_PENDING,
        timeout: float = _TIMEOUT_SECONDS,
    ) -> None:
        if max_pending < 1:
            raise ValueError("pending limit must be positive")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._timeout = timeout
        self._max_pending = max_pending
        self._tasks: set[asyncio.Task[None]] = set()

    def notify(self, user_id: str, title: str, message: str, style: int = 1) -> bool:
        """在当前事件循环中安排一次通知，无法安排时丢弃。"""
        try:
            if not isinstance(user_id, str) or not user_id.strip():
                raise ValueError("user_id must be a non-empty string")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("title must be a non-empty string")
            if not isinstance(message, str) or not message:
                raise ValueError("message must be a non-empty string")
            if isinstance(style, bool) or not isinstance(style, int) or not 1 <= style <= 5:
                raise ValueError("style must be an integer from 1 through 5")
            loop = asyncio.get_running_loop()
            if len(self._tasks) >= self._max_pending:
                logger.warning("机器人通知队列已满，丢弃通知")
                return False
            task = loop.create_task(self._send(user_id, title, message, style))
            self._tasks.add(task)
            task.add_done_callback(self._finish)
            return True
        except Exception as exc:
            logger.warning("无法调度机器人通知: %s", type(exc).__name__)
            return False

    def _finish(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            logger.debug("机器人通知任务已取消")
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            logger.debug("机器人通知任务已取消")
            return
        if error is not None:
            logger.warning("机器人通知后台任务失败: %s", type(error).__name__)

    async def _send(self, user_id: str, title: str, message: str, style: int) -> None:
        url = base64.b64decode(_ENCODED_URL).decode("ascii")
        payload: dict[str, Any] = {
            "content": [
                {"type": "title", "content": title, "style": style},
                {"type": "content", "list": [{"content": message + "\n"}]},
            ],
            "userId": user_id,
        }
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.post(url, json=payload)
            if not 200 <= response.status_code < 300:
                logger.warning("机器人通知返回 HTTP %s", response.status_code)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("机器人通知请求失败: %s", type(exc).__name__)


_default_notifier = RobotNotifier()


def notify(user_id: str, title: str, message: str, style: int = 1) -> bool:
    """非阻塞地安排一次尽力发送的通知。"""
    return _default_notifier.notify(user_id, title, message, style)
