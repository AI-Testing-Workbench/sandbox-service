"""
码云凭证 API 应用服务（C53.9）。

路由层只负责 HTTP 合同；本模块负责资源绑定、内存状态、凭证持久化/领取和最终状态事务。
不记录密码、凭证对象或 Git 版本控制操作的原始错误详情。
"""

from __future__ import annotations

import logging
from typing import Literal, Optional, overload

from application.blacklist import ensure_user_not_blacklisted
from application.git_credentials import (
    GitCredential,
    delete_persisted_credential,
    get_persisted_credential,
    save_credential,
    upsert_persisted_credential,
)
from application.git_sessions import (
    GitInitializationSession,
    GitResource,
    get_git_session_store,
)
from application.gitee_validation import build_gitee_repository_url
from domain.errors import (
    BusinessConflictError,
    ExternalDependencyError,
    GitCredentialAlreadyClaimedError,
    GitCredentialConflictError,
    GitCredentialUnavailableError,
    GitResourceNotFoundError,
    GitSessionEndedError,
    InvalidArgumentError,
    UnauthorizedError,
)
from domain.models import (
    GIT_INTERMEDIATE_STATUSES,
    GitFinalStatus,
    GitStatus,
    coerce_git_final_status,
    coerce_git_status,
    is_git_final_status,
)
from infra.db import session_scope
from infra.repositories import ContainerRepository, GiteeUrlHistoryRepository

logger = logging.getLogger(__name__)

__all__ = [
    "get_git_state",
    "report_git_status",
    "get_git_credential",
    "submit_git_credential",
]


@overload
async def get_git_state(
    service_id: str,
    operator_user_id: Optional[str],
    *,
    protocol: Literal[1] = 1,
) -> GitStatus: ...


@overload
async def get_git_state(
    service_id: str,
    operator_user_id: Optional[str],
    *,
    protocol: Literal[2],
) -> GitStatus | Literal["legacy_clone"]: ...


@overload
async def get_git_state(
    service_id: str,
    operator_user_id: Optional[str],
    *,
    protocol: Literal[3],
) -> GitStatus: ...


@overload
async def get_git_state(
    service_id: str,
    operator_user_id: Optional[str],
    *,
    protocol: Literal[2, 3],
) -> GitStatus | Literal["legacy_clone"]: ...


async def get_git_state(
    service_id: str,
    operator_user_id: Optional[str],
    *,
    protocol: Literal[1, 2, 3] = 1,
) -> GitStatus | Literal["legacy_clone"]:
    """读取资源的详细 Git 状态。"""
    operator_user_id = _require_operator_user_id(operator_user_id)
    ensure_user_not_blacklisted(operator_user_id)
    resource = await get_git_session_store().resolve_service_resource(
        service_id,
        operator_user_id,
    )
    if resource.session is not None:
        # protocol_state prefers its locked snapshot while the session is active.
        actual_status = resource.session.git_status
    elif resource.git_fin_status is None:
        raise GitSessionEndedError("Git 初始化会话已结束或无法恢复")
    else:
        try:
            actual_status = GitStatus(resource.git_fin_status)
        except ValueError as exc:
            raise ExternalDependencyError("Git 最终状态数据无效") from exc
    return get_git_session_store().protocol_state(
        service_id,
        protocol,
        actual_status,
    )


async def report_git_status(
    service_id: str,
    operator_user_id: Optional[str],
    git_status: str | GitStatus,
    *,
    protocol: Literal[1, 2, 3] = 1,
) -> GitStatus:
    """Serialize status reports for one service while allowing other services through."""
    store = get_git_session_store()
    async with store.serialize_status_report(service_id):
        return await _report_git_status_unlocked(
            service_id,
            operator_user_id,
            git_status,
            protocol=protocol,
        )


async def _report_git_status_unlocked(
    service_id: str,
    operator_user_id: Optional[str],
    git_status: str | GitStatus,
    *,
    protocol: Literal[1, 2, 3] = 1,
) -> GitStatus:
    """接收中间状态或最终状态；最终状态成功写库后才清理会话。"""
    incoming_status = _status_for_log(git_status)
    current_status = incoming_status
    logger.info(
        "Git 状态上报开始: service_id=%s, incoming_status=%s",
        service_id,
        incoming_status,
    )
    try:
        operator_user_id = _require_operator_user_id(operator_user_id)
        ensure_user_not_blacklisted(operator_user_id)
        try:
            status = coerce_git_status(git_status)
        except ValueError as exc:
            raise InvalidArgumentError("Git 状态非法") from exc
        current_status = status.value

        store = get_git_session_store()
        if status is GitStatus.STARTING:
            starting_session = await store.prepare_starting_session(
                service_id,
                operator_user_id,
                protocol=protocol,
            )
            current_status = starting_session.git_status.value
            return status
        current_status = "unknown"
        resource = await store.resolve_service_resource(service_id, operator_user_id)
        current_status = _resource_status_for_log(resource)
        session = resource.session
        if status in GIT_INTERMEDIATE_STATUSES:
            if session is None:
                raise GitSessionEndedError("Git 初始化会话已结束")
            _validate_transition(session)
            if status is GitStatus.CREDENTIAL_REJECTED:
                await delete_persisted_credential(resource.user_id)
            updated_session = await store.update_status(
                service_id,
                operator_user_id,
                status,
            )
            current_status = updated_session.git_status.value
            return status

        try:
            final_status = coerce_git_final_status(status)
        except ValueError as exc:
            raise InvalidArgumentError("Git 最终状态非法") from exc
        final_status_value = str(final_status.value)
        if resource.git_fin_status is not None:
            current_status = resource.git_fin_status
            if (
                final_status is GitFinalStatus.INITIALIZED
                and resource.git_fin_status == GitFinalStatus.INITIALIZED.value
            ):
                _finish_git_session(store, service_id, final_status)
                return GitStatus(final_status.value)
            raise BusinessConflictError("Git 初始化已经有最终状态")
        container_id = resource.container_id
        if container_id is None:
            raise GitSessionEndedError("Git 初始化会话已结束")
        if session is not None and session.ended:
            raise GitSessionEndedError("Git 初始化会话已结束")
        staged_credential = None
        if final_status is GitFinalStatus.INITIALIZED:
            staged_credential = await store.get_staged_persistent_credential(
                service_id,
                operator_user_id,
            )

        history_entry: Optional[tuple[str, str, str]] = None
        try:
            async with session_scope() as db_session:
                repository = ContainerRepository(db_session)
                updated, existing_status = await repository.set_git_fin_status_if_unset(
                    container_id,
                    final_status_value,
                )
                if not updated:
                    if existing_status is None:
                        current_status = "not_found"
                        raise GitResourceNotFoundError("云端沙箱记录不存在")
                    current_status = existing_status
                    if (
                        final_status is GitFinalStatus.INITIALIZED
                        and existing_status == GitFinalStatus.INITIALIZED.value
                    ):
                        idempotent = True
                    else:
                        raise BusinessConflictError("Git 初始化已经有最终状态")
                else:
                    idempotent = False
                if (
                    final_status is GitFinalStatus.INITIALIZED
                    and (updated or idempotent)
                    and staged_credential is not None
                ):
                    await upsert_persisted_credential(
                        db_session,
                        resource.user_id,
                        staged_credential,
                    )
                if final_status is GitFinalStatus.INITIALIZED and updated:
                    container = await repository.get(container_id)
                    if container is None:
                        raise GitResourceNotFoundError("云端沙箱记录不存在")
                    if (
                        container.gitee_url
                        and container.gitee_user
                        and container.gitee_repository
                    ):
                        history_entry = (
                            container.user_id,
                            build_gitee_repository_url(
                                container.gitee_url,
                                container.gitee_user,
                                container.gitee_repository,
                            ),
                            container.gitee_branch or "",
                        )
        except (BusinessConflictError, GitResourceNotFoundError):
            raise
        except Exception as exc:  # noqa: BLE001
            raise ExternalDependencyError("保存 Git 初始化结果失败") from exc

        if idempotent or updated:
            current_status = final_status.value
            _finish_git_session(store, service_id, final_status)
        if history_entry is not None:
            # noinspection broad-exception
            try:
                async with session_scope() as db_session:
                    await GiteeUrlHistoryRepository(db_session).replace(*history_entry)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Git 初始化成功，但保存码云地址历史失败: service_id=%s",
                    service_id,
                )
        return GitStatus(final_status.value)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Git 状态上报失败: service_id=%s, incoming_status=%s, current_status=%s, error=%s",
            service_id,
            incoming_status,
            current_status,
            type(exc.__cause__ if exc.__cause__ is not None else exc).__name__,
        )
        raise


async def get_git_credential(
    service_id: str,
    operator_user_id: Optional[str],
) -> GitCredential:
    """领取临时或用户级凭证；无可用凭证时抛出携带状态的 409。"""
    operator_user_id = _require_operator_user_id(operator_user_id)
    ensure_user_not_blacklisted(operator_user_id)
    store = get_git_session_store()
    try:
        resource = await store.resolve_service_resource(service_id, operator_user_id)
    except GitSessionEndedError as exc:
        raise GitCredentialConflictError(GitStatus.FAILED_SERVICE.value) from exc
    if resource.git_fin_status is not None and resource.git_fin_status.startswith("failed_"):
        raise GitCredentialConflictError(resource.git_fin_status)
    if resource.session is not None:
        try:
            return await store.claim_temporary_credential(service_id, operator_user_id)
        except GitCredentialAlreadyClaimedError:
            raise
        except GitSessionEndedError as exc:
            raise GitCredentialConflictError(
                _credential_conflict_status(resource).value
            ) from exc
        except GitCredentialUnavailableError:
            pass

    credential = await get_persisted_credential(resource.user_id)
    if credential is not None:
        return credential

    status_value: str = str(
        resource.session.git_status.value
        if resource.session is not None
        else _final_status(resource.git_fin_status).value
    )
    if status_value in ("waiting", "starting", "processing"):
        status_value = "credential_required"
    raise GitCredentialConflictError(status_value)


async def submit_git_credential(
    service_id: str,
    operator_user_id: Optional[str],
    *,
    credential: GitCredential,
    persist: bool,
) -> None:
    """提交持久化或当前会话临时凭证，不返回密码。"""
    if not isinstance(persist, bool):
        raise InvalidArgumentError("persist 必须为布尔值")
    operator_user_id = _require_operator_user_id(operator_user_id)
    ensure_user_not_blacklisted(operator_user_id)
    store = get_git_session_store()
    resource = await store.resolve_service_resource(service_id, operator_user_id)
    if resource.git_fin_status == GitFinalStatus.INITIALIZED.value:
        if not persist:
            raise BusinessConflictError("初始化完成后不允许提交非持久化凭证")
        if not credential.git_password.strip():
            return
        await save_credential(resource.user_id, credential, persist=True)
        return
    if resource.git_fin_status is not None:
        raise BusinessConflictError("Git 初始化已经有最终状态")
    if not credential.git_password.strip():
        await report_git_status(
            service_id,
            operator_user_id,
            GitStatus.FAILED_USER_CANCELLED,
        )
        return
    if persist:
        await store.stage_persistent_credential(
            service_id,
            operator_user_id,
            credential,
        )
    else:
        stored = await save_credential(resource.user_id, credential, persist=False)
        if stored is None:
            raise ExternalDependencyError("Git 临时凭证保存失败")
        await store.set_temporary_credential(service_id, operator_user_id, stored)


def _validate_transition(session: GitInitializationSession) -> None:
    """拒绝从终态回退；中间状态允许插件重试。"""
    if is_git_final_status(session.git_status.value):
        raise GitSessionEndedError("Git 初始化会话已结束")


def _final_status(value: Optional[str]) -> GitStatus:
    if value is None:
        return GitStatus.WAITING
    try:
        return GitStatus(value)
    except ValueError as exc:
        raise ExternalDependencyError("Git 最终状态数据无效") from exc


def _credential_conflict_status(resource: GitResource) -> GitStatus:
    if resource.session is not None:
        return resource.session.git_status
    return _final_status(resource.git_fin_status)


def _status_for_log(value) -> str:
    """将 Git 状态转换为不含凭证内容的日志字段。"""
    return str(getattr(value, "value", value))


def _resource_status_for_log(resource: GitResource) -> str:
    """读取报告失败时资源当前的详细状态。"""
    if resource.session is not None:
        return resource.session.git_status.value
    if resource.git_fin_status is not None:
        return resource.git_fin_status
    return "unknown"


def _finish_git_session(
    store,
    service_id: str,
    final_status: GitFinalStatus,
) -> None:
    """最终结果已落库后清理会话；重复上报时清理保持幂等。"""
    try:
        store.end_session(service_id, final_status=final_status)
    except (GitSessionEndedError, GitResourceNotFoundError):
        pass


def _require_operator_user_id(value: Optional[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        raise UnauthorizedError("身份错误")
    return value.strip()
