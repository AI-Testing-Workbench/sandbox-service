"""从 OpenCode Auth API 补齐当前后端缺失的 TestAgent API Token。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from random import uniform
from time import monotonic

from config import Constants
from domain.models import ContainerStatus, map_runtime_state
from infra.db import session_scope
from infra.opensandbox import rewrite_loopback_endpoint
from infra.opencode import OpenCodeServerAuthClient
from infra.repositories import ContainerRepository

logger = logging.getLogger(__name__)

__all__ = ["fill_missing_api_tokens"]

_TOKEN_RETRY_BASE_SECONDS = 5.0
_TOKEN_RETRY_MAX_SECONDS = 300.0
_TOKEN_RETRY_MAX_FAILURES = 7


@dataclass(frozen=True)
class _TokenRetryState:
    failure_count: int
    retry_at: float


_token_retry_states: dict[tuple[str, str], _TokenRetryState] = {}


def _record_token_retry(key: tuple[str, str]) -> None:
    previous = _token_retry_states.get(key)
    failure_count = min(
        (previous.failure_count if previous is not None else 0) + 1,
        _TOKEN_RETRY_MAX_FAILURES,
    )
    base_delay = min(
        _TOKEN_RETRY_BASE_SECONDS * (2 ** (failure_count - 1)),
        _TOKEN_RETRY_MAX_SECONDS,
    )
    delay = min(
        uniform(base_delay * 0.8, base_delay * 1.2),
        _TOKEN_RETRY_MAX_SECONDS,
    )
    _token_retry_states[key] = _TokenRetryState(
        failure_count=failure_count,
        retry_at=monotonic() + delay,
    )


async def fill_missing_api_tokens(service_id: str | None = None) -> None:
    """Fetch tokens only for active, unstopped services with a RUNNING backend."""
    from application.container import get_opensandbox_client

    async with session_scope() as session:
        repository = ContainerRepository(session)
        if service_id is None:
            rows = await repository.list_active()
        else:
            row = await repository.get_by_service_id(service_id)
            rows = [row] if row is not None and row.deleted_at is None else []
        candidates = [
            (row.service_id, row.container_id)
            for row in rows
            if row.stop_at is None and not row.api_token
        ]

    candidate_keys = set(candidates)
    stale_keys = (
        _token_retry_states.keys() - candidate_keys
        if service_id is None
        else {
            key
            for key in _token_retry_states
            if key[0] == service_id and key not in candidate_keys
        }
    )
    for stale_key in stale_keys:
        _token_retry_states.pop(stale_key, None)

    updated = 0
    for service_id, container_id in candidates:
        key = (service_id, container_id)
        retry_state = _token_retry_states.get(key)
        if retry_state is not None and monotonic() < retry_state.retry_at:
            continue

        stage = "status"
        try:
            client = get_opensandbox_client()
            status = await client.get_status(container_id)
            if map_runtime_state(getattr(status, "state", None)) is not ContainerStatus.RUNNING:
                continue

            stage = "endpoint"
            endpoint = await client.get_endpoint(
                container_id,
                Constants.CONTAINER_TSCODE_API_PORT.value,
            )
            api_url = getattr(endpoint, "endpoint", None)
            if not isinstance(api_url, str) or not api_url.strip():
                raise ValueError("OpenCode API endpoint is unavailable")
            api_url = rewrite_loopback_endpoint(api_url)

            stage = "auth"
            token = await OpenCodeServerAuthClient(api_url).get_token()

            stage = "persistence"
            async with session_scope() as session:
                stored = await ContainerRepository(session).set_api_token_if_missing(
                    service_id=service_id,
                    expected_container_id=container_id,
                    api_token=token,
                )
            if stored:
                _token_retry_states.pop(key, None)
                updated += 1
                continue

            async with session_scope() as session:
                current = await ContainerRepository(session).get_by_service_id(service_id)
            still_eligible = (
                current is not None
                and current.container_id == container_id
                and current.deleted_at is None
                and current.stop_at is None
                and not current.api_token
            )
            if not still_eligible:
                _token_retry_states.pop(key, None)
                continue
            raise RuntimeError("条件写入未更新且当前服务仍符合 Token 补齐条件")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 one container must not stop the scan
            _record_token_retry(key)
            logger.warning(
                "自动获取 API Token 失败: service_id=%s container_id=%s stage=%s error=%s",
                service_id,
                container_id,
                stage,
                type(exc).__name__,
            )

    if updated:
        logger.info("自动补齐 OpenCode API Token: 更新 %d 个容器", updated)
