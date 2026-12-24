"""
Git 初始化内存会话（Git 凭证设计报告 §1.2、§2.3、§2.5）。

- 创建阶段使用预生成的 `service_id`，OpenSandbox 成功后绑定真实 `container_id`。
- 中间 Git 状态和非持久化凭证只保存在当前进程内存。
- Git 操作只接受 `service_id`；真实 `container_id` 仅保存在创建会话内部用于落库绑定。
- 结束会话时清除明文凭证并移除活跃映射；启动恢复窗口内可从未完成的持久化
  容器记录重新建立初始化会话。
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import AsyncIterator, Literal, NoReturn, Optional
from uuid import uuid4

from application.blacklist import ensure_user_not_blacklisted
from domain.errors import (
    BusinessConflictError,
    GitCredentialAlreadyClaimedError,
    GitCredentialUnavailableError,
    GitResourceNotFoundError,
    GitResourceUserMismatchError,
    GitSessionEndedError,
    InvalidArgumentError,
    UnauthorizedError,
)
from domain.models import (
    GitFinalStatus,
    GitStatus,
    coerce_git_final_status,
    coerce_git_status,
)
from infra.db import session_scope
from infra.repositories import ContainerRepository
from application.git_credentials import GitCredential, validate_credential

__all__ = [
    "GitInitializationSession",
    "GitResource",
    "GitSessionStore",
    "get_git_session_store",
]

_ENDED_SERVICE_ID_LIMIT = 4096
_STARTING_RECOVERY_WINDOW = timedelta(minutes=5)


@dataclass
class GitInitializationSession:
    """当前进程内的 Git 初始化或运行期临时凭证会话。"""

    service_id: Optional[str]
    service_user: str
    container_id: Optional[str] = None
    git_status: GitStatus = GitStatus.WAITING
    container_running: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    credential_available: bool = False
    temporary_git_username: Optional[str] = None
    temporary_git_email: Optional[str] = None
    temporary_git_password: Optional[str] = field(default=None, repr=False)
    temporary_type: Optional[str] = None
    staged_persistent_credential: Optional[GitCredential] = field(
        default=None,
        repr=False,
    )
    credential_claimed: bool = False
    ended: bool = False
    suspended: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    skip_git: bool = False
    v2_starting_seen: bool = False
    v3_starting_seen: bool = False
    v1_starting_seen: bool = False
    v1_compat_waiting_pending: bool = True

    def clear_temporary_credential(self, *, claimed: bool = False) -> None:
        """清除会话中未验证的凭证和已领取凭证的来源标记。"""
        self.temporary_git_username = None
        self.temporary_git_email = None
        self.temporary_git_password = None
        self.temporary_type = None
        self.staged_persistent_credential = None
        self.credential_available = False
        self.credential_claimed = claimed


@dataclass(frozen=True)
class GitResource:
    """资源解析结果；`session` 仅供服务内部使用，不参与响应。"""

    user_id: str
    service_id: Optional[str]
    container_id: Optional[str]
    git_fin_status: Optional[str] = None
    session: Optional[GitInitializationSession] = field(default=None, repr=False)


class GitSessionStore:
    """线程安全的 Git 内存会话存储。"""

    def __init__(self) -> None:
        self._lock = RLock()
        self._by_service_id: dict[str, GitInitializationSession] = {}
        self._by_container_id: dict[str, GitInitializationSession] = {}
        self._ended_service_sessions: dict[
            str, tuple[str, Optional[GitStatus], datetime, bool, bool, bool, bool, bool]
        ] = {}
        self._ended_service_order: deque[str] = deque()
        self._report_locks: dict[
            tuple[int, str], tuple[asyncio.Lock, int]
        ] = {}

    @asynccontextmanager
    async def serialize_status_report(self, service_id: str) -> AsyncIterator[None]:
        """Serialize Git reports per service without blocking container lifecycle gates."""
        loop = asyncio.get_running_loop()
        key = (id(loop), _require_id(service_id, "service_id"))
        with self._lock:
            entry = self._report_locks.get(key)
            lock, users = entry if entry is not None else (asyncio.Lock(), 0)
            self._report_locks[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            with self._lock:
                current = self._report_locks.get(key)
                if current is not None and current[0] is lock:
                    if current[1] == 1:
                        self._report_locks.pop(key, None)
                    else:
                        self._report_locks[key] = (lock, current[1] - 1)

    def create_session(
        self,
        service_user: str,
        *,
        service_id: Optional[str] = None,
        wait_for_container: bool = False,
        skip_git: bool = False,
    ) -> GitInitializationSession:
        """创建以 `waiting` 为初始态的会话，可选择等待容器运行信号。"""
        service_user = _require_id(service_user, "service_user")
        resolved_service_id = _require_id(service_id, "service_id") if service_id else str(uuid4())
        with self._lock:
            if (
                resolved_service_id in self._by_service_id
                or resolved_service_id in self._by_container_id
                or resolved_service_id in self._ended_service_sessions
            ):
                raise BusinessConflictError("Git service_id 已被占用")
            session = GitInitializationSession(
                service_id=resolved_service_id,
                service_user=service_user,
                skip_git=skip_git,
                v1_compat_waiting_pending=not skip_git,
            )
            if not wait_for_container:
                session.container_running.set()
            self._by_service_id[resolved_service_id] = session
            return session

    def mark_container_running(self, service_id: str) -> GitInitializationSession:
        """确认运行时已进入 RUNNING，并开放 Git 启动状态上报。"""
        service_id = _require_id(service_id, "service_id")
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is None:
                self._raise_missing_active_session(service_id)
            if session.ended or session.suspended:
                raise GitSessionEndedError("Git 初始化会话已结束")
            session.git_status = GitStatus.WAITING
            session.container_running.set()
            return session

    def bind_container_id(
        self,
        service_id: str,
        container_id: str,
    ) -> GitInitializationSession:
        """将 OpenSandbox 真实容器 ID 绑定到初始化会话。"""
        service_id = _require_id(service_id, "service_id")
        container_id = _require_id(container_id, "container_id")
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is None:
                self._raise_missing_active_session(service_id)
            existing = self._by_container_id.get(container_id)
            if existing is not None and existing is not session:
                raise BusinessConflictError("Git container_id 已被其他会话占用")
            if session.container_id is not None and session.container_id != container_id:
                raise BusinessConflictError("Git 会话已绑定其他 container_id")
            session.container_id = container_id
            self._by_container_id[container_id] = session
            return session

    def set_session_created_at(self, service_id: str, value: str) -> None:
        """Align compatibility and recovery deadlines with the persisted container time."""
        created_at = _parse_created_at(value)
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is None or session.ended:
                raise GitSessionEndedError("Git 初始化会话已结束")
            session.created_at = created_at

    def replace_container_id(
        self,
        service_id: str,
        previous_container_id: str,
        new_container_id: str,
    ) -> bool:
        """Move an active Git session to a rebuilt backend without resetting it."""
        service_id = _require_id(service_id, "service_id")
        previous_container_id = _require_id(previous_container_id, "container_id")
        new_container_id = _require_id(new_container_id, "container_id")
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is None or session.ended:
                return False
            if session.container_id == new_container_id:
                return True
            if session.container_id != previous_container_id:
                raise BusinessConflictError("Git 会话未绑定预期的 container_id")
            existing = self._by_container_id.get(new_container_id)
            if existing is not None and existing is not session:
                raise BusinessConflictError("Git container_id 已被其他会话占用")
            self._by_container_id.pop(previous_container_id, None)
            session.container_id = new_container_id
            self._by_container_id[new_container_id] = session
            return True

    def suspend_session(self, service_id: str) -> None:
        """Drop temporary credentials while preserving an in-progress state for Restore."""
        service_id = _require_id(service_id, "service_id")
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is None or session.ended:
                return
            session.clear_temporary_credential()
            session.suspended = True

    def resume_suspended_session(self, service_id: str) -> bool:
        """Re-enable the same session after the business record has been restored."""
        service_id = _require_id(service_id, "service_id")
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is None or session.ended or not session.suspended:
                return False
            session.suspended = False
            return True

    async def resolve_service_resource(
        self,
        service_id: str,
        operator_user_id: str,
    ) -> GitResource:
        """只按 `service_id` 解析 Git 资源并校验请求用户绑定。"""
        service_id = _require_id(service_id, "service_id")
        operator_user_id = _require_operator_user_id(operator_user_id)

        suspended_session: Optional[GitInitializationSession] = None
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is not None:
                _ensure_user_match(session.service_user, operator_user_id)
                if session.suspended:
                    suspended_session = session
                else:
                    return GitResource(
                        user_id=session.service_user,
                        service_id=session.service_id,
                        container_id=session.container_id,
                        git_fin_status=(
                            GitFinalStatus.INITIALIZED.value
                            if session.service_id is None
                            else None
                        ),
                        session=session,
                    )
            else:
                ended = self._ended_service_sessions.get(service_id)
                if ended is not None:
                    ended_user, ended_status, *_ = ended
                    _ensure_user_match(ended_user, operator_user_id)
                    if ended_status is None:
                        raise GitSessionEndedError("Git 初始化会话已结束")
        # 初始化会话清理或服务重启后，从持久化容器记录恢复最终 service_id。
        async with session_scope() as db_session:
            row = await ContainerRepository(db_session).get_by_service_id(service_id)
        if row is None or row.deleted_at is not None:
            raise GitResourceNotFoundError("Git service_id 不存在")
        _ensure_user_match(row.user_id, operator_user_id)
        if suspended_session is not None:
            with self._lock:
                if (
                    self._by_service_id.get(service_id) is suspended_session
                    and suspended_session.suspended
                    and not suspended_session.ended
                ):
                    existing = self._by_container_id.get(row.container_id)
                    if existing is not None and existing is not suspended_session:
                        raise BusinessConflictError("Git container_id 已被其他会话占用")
                    if suspended_session.container_id != row.container_id:
                        if suspended_session.container_id is not None:
                            self._by_container_id.pop(suspended_session.container_id, None)
                        suspended_session.container_id = row.container_id
                        self._by_container_id[row.container_id] = suspended_session
                    suspended_session.suspended = False
                    return GitResource(
                        user_id=row.user_id,
                        service_id=service_id,
                        container_id=row.container_id,
                        git_fin_status=row.git_fin_status,
                        session=suspended_session,
                    )
        if row.git_fin_status is None:
            raise GitSessionEndedError("Git 初始化会话无法恢复")
        return GitResource(
            user_id=row.user_id,
            service_id=service_id,
            container_id=row.container_id,
            git_fin_status=row.git_fin_status,
        )

    async def update_status(
        self,
        service_id: str,
        operator_user_id: str,
        git_status: str | GitStatus,
    ) -> GitInitializationSession:
        """更新活跃会话的详细 Git 状态；不写数据库。"""
        try:
            status = coerce_git_status(git_status)
        except ValueError as exc:
            raise InvalidArgumentError("Git 状态非法") from exc
        if status is GitStatus.STARTING:
            raise BusinessConflictError("starting 状态必须通过容器运行就绪门控")
        resource = await self.resolve_service_resource(service_id, operator_user_id)
        if resource.session is None:
            raise GitSessionEndedError("Git 初始化会话已结束")
        with self._lock:
            if resource.session.ended or resource.session.suspended:
                raise GitSessionEndedError("Git 初始化会话已结束")
            if status is GitStatus.CREDENTIAL_REJECTED:
                resource.session.clear_temporary_credential()
            resource.session.git_status = status
            return resource.session

    def protocol_state(
        self,
        service_id: str,
        protocol: int,
        fallback_status: GitStatus,
    ) -> GitStatus | Literal["legacy_clone"]:
        """Return a compatibility view while leaving the actual Git status intact."""
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is not None:
                status = session.git_status
                created_at = session.created_at
                skip_git = session.skip_git
                v2_starting_seen = session.v2_starting_seen
                v3_starting_seen = session.v3_starting_seen
                v1_starting_seen = session.v1_starting_seen
                waiting_pending = session.v1_compat_waiting_pending
            else:
                ended = self._ended_service_sessions.get(service_id)
                if ended is None:
                    return fallback_status
                (
                    _,
                    ended_status,
                    created_at,
                    skip_git,
                    v2_starting_seen,
                    v3_starting_seen,
                    v1_starting_seen,
                    waiting_pending,
                ) = ended
                status = ended_status or fallback_status

            within_window = _within_starting_recovery_window(created_at)
            if protocol == 1 and not within_window:
                if session is not None:
                    session.v1_compat_waiting_pending = False
                elif service_id in self._ended_service_sessions:
                    ended = self._ended_service_sessions[service_id]
                    self._ended_service_sessions[service_id] = (*ended[:7], False)
                return status

            if protocol == 2:
                # Authorized protocol-2 state access ends the V1 projection atomically.
                if session is not None:
                    session.v1_compat_waiting_pending = False
                else:
                    ended = self._ended_service_sessions.get(service_id)
                    if ended is not None:
                        self._ended_service_sessions[service_id] = (*ended[:7], False)

            if protocol == 3:
                return status
            if (
                protocol == 2
                and not skip_git
                and not v2_starting_seen
                and not v3_starting_seen
                and not v1_starting_seen
            ):
                return "legacy_clone"
            if protocol == 1 and not skip_git and waiting_pending:
                if session is not None:
                    session.v1_compat_waiting_pending = False
                else:
                    ended = self._ended_service_sessions[service_id]
                    self._ended_service_sessions[service_id] = (*ended[:7], False)
                return GitStatus.WAITING
            return status

    def ordinary_git_projection(
        self,
        service_id: Optional[str],
        git_fin_status: Optional[str],
    ) -> Optional[str]:
        """Mask only the public ordinary-container Git projection during V1 handoff."""
        if service_id is None:
            return git_fin_status
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is not None:
                if (
                    not session.skip_git
                    and session.v1_compat_waiting_pending
                    and _within_starting_recovery_window(session.created_at)
                ):
                    return "pending"
                return git_fin_status
            ended = self._ended_service_sessions.get(service_id)
            if ended is None:
                return git_fin_status
            _, _, created_at, skip_git, _, _, _, waiting_pending = ended
            if (
                not skip_git
                and waiting_pending
                and _within_starting_recovery_window(created_at)
            ):
                return "pending"
            return git_fin_status

    def note_protocol_starting(self, service_id: str, protocol: int) -> None:
        """Record which protocol accepted starting without changing Git status."""
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is not None:
                self._mark_protocol_starting_locked(session, protocol)
                return
            ended = self._ended_service_sessions.get(service_id)
            if ended is None:
                return
            values = list(ended)
            if protocol == 1:
                values[6] = True
                values[7] = False
            elif protocol == 2:
                values[4] = True
            elif protocol == 3:
                values[5] = True
            self._ended_service_sessions[service_id] = tuple(values)  # type: ignore[assignment]

    @staticmethod
    def _mark_protocol_starting_locked(
        session: GitInitializationSession,
        protocol: int,
    ) -> None:
        if protocol == 1:
            session.v1_starting_seen = True
            session.v1_compat_waiting_pending = False
        elif protocol == 2:
            session.v2_starting_seen = True
        elif protocol == 3:
            session.v3_starting_seen = True

    async def prepare_starting_session(
        self,
        service_id: str,
        operator_user_id: str,
        *,
        protocol: int = 1,
    ) -> GitInitializationSession:
        """等待容器运行就绪后将本次 Git 会话置于 `starting`。

        容器入口进程可能在 OpenSandbox/Kubernetes 重启后重新执行。只要容器
        仍处于创建后的恢复窗口内，就允许当前进程的活跃会话或已丢失的进程
        会话重新进入 `starting`；首次进入时必须先经过 `waiting` 和容器运行信号，
        必要时清除该容器的旧 Git 终态。
        """
        service_id = _require_id(service_id, "service_id")
        operator_user_id = _require_operator_user_id(operator_user_id)

        ended: Optional[
            tuple[str, Optional[GitStatus], datetime, bool, bool, bool, bool, bool]
        ] = None
        session_to_reset: Optional[GitInitializationSession] = None
        session_to_prepare: Optional[GitInitializationSession] = None
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is not None:
                _ensure_user_match(session.service_user, operator_user_id)
                if session.suspended:
                    raise GitSessionEndedError("Git 会话随业务删除暂停")
                if session.ended:
                    session_to_reset = session
                else:
                    session_to_prepare = session
            else:
                ended = self._ended_service_sessions.get(service_id)
                if ended is not None:
                    ended_user, ended_status, *_ = ended
                    was_skip_git = ended[3]
                    _ensure_user_match(ended_user, operator_user_id)
                    if was_skip_git and ended_status is GitStatus.INITIALIZED:
                        raise GitSessionEndedError(
                            "skip_git 已完成的 Git 状态不能重新初始化"
                        )

        if session_to_prepare is None and session_to_reset is None:
            # 进程重启或 discard_session 后，从记录恢复近期初始化会话。
            async with session_scope() as db_session:
                row = await ContainerRepository(db_session).get_by_service_id(service_id)

            if row is None:
                if ended is not None:
                    raise GitSessionEndedError("Git 初始化会话已结束")
                raise GitResourceNotFoundError("Git service_id 不存在")
            _ensure_user_match(row.user_id, operator_user_id)
            if row.deleted_at is not None:
                raise GitResourceNotFoundError("Git service_id 不存在")
            if not row.container_id or not _within_starting_recovery_window(row.created_at):
                raise GitSessionEndedError("Git 初始化会话无法恢复")
            if row.git_fin_status is not None:
                async with session_scope() as db_session:
                    repository = ContainerRepository(db_session)
                    if not await repository.clear_git_fin_status_for_recovery(row.container_id):
                        raise GitSessionEndedError("Git 初始化会话无法恢复")

            with self._lock:
                # 读取数据库期间若另一个请求已恢复会话，复用其状态。
                existing = self._by_service_id.get(service_id)
                if existing is not None:
                    _ensure_user_match(existing.service_user, operator_user_id)
                    if existing.ended:
                        session_to_reset = existing
                    else:
                        session_to_prepare = existing
                else:
                    existing_by_container = self._by_container_id.get(row.container_id)
                    if existing_by_container is not None:
                        raise BusinessConflictError("Git container_id 已被其他会话占用")
                    previous = self._ended_service_sessions.get(service_id)
                    if previous is not None:
                        _ensure_user_match(previous[0], operator_user_id)
                    session = GitInitializationSession(
                        service_id=service_id,
                        service_user=row.user_id,
                        created_at=_parse_created_at(row.created_at),
                        container_id=row.container_id,
                        skip_git=previous[3] if previous is not None else False,
                        v2_starting_seen=previous[4] if previous is not None else False,
                        v3_starting_seen=previous[5] if previous is not None else False,
                        v1_starting_seen=previous[6] if previous is not None else False,
                        v1_compat_waiting_pending=previous[7] if previous is not None else True,
                    )
                    session.container_running.set()
                    self._by_service_id[service_id] = session
                    self._by_container_id[row.container_id] = session
                    if ended is not None:
                        self._forget_ended_service_session(service_id)
                    session_to_prepare = session

        if session_to_prepare is not None:
            return await self._prepare_or_reset_starting_session(
                service_id,
                session_to_prepare,
                protocol,
            )

        if session_to_reset is not None:
            return await self._reset_session_to_starting(session_to_reset, protocol)
        self._raise_missing_active_session(service_id)

    async def _prepare_or_reset_starting_session(
        self,
        service_id: str,
        session: GitInitializationSession,
        protocol: int,
    ) -> GitInitializationSession:
        """Wait for runtime readiness before resuming or resetting a session."""
        await session.container_running.wait()
        with self._lock:
            if (
                session.ended
                or session.suspended
                or self._by_service_id.get(service_id) is not session
            ):
                self._raise_missing_active_session(service_id)
            if session.git_status in (GitStatus.WAITING, GitStatus.STARTING):
                session.git_status = GitStatus.STARTING
                self._mark_protocol_starting_locked(session, protocol)
                return session
        return await self._reset_session_to_starting(session, protocol)

    async def _reset_session_to_starting(
        self,
        session: GitInitializationSession,
        protocol: int = 1,
    ) -> GitInitializationSession:
        if not _within_starting_recovery_window(session.created_at):
            raise BusinessConflictError("Git 状态不能回退到 starting")
        if session.container_id is None:
            raise GitSessionEndedError("Git 初始化会话已结束")
        await self._clear_persisted_final_status(session.container_id)
        with self._lock:
            if (
                session.service_id is None
                or session.suspended
                or self._by_service_id.get(session.service_id) is not session
            ):
                raise GitSessionEndedError("Git 初始化会话已结束")
            session.clear_temporary_credential()
            session.ended = False
            session.git_status = GitStatus.WAITING
            session.container_running.set()
            session.git_status = GitStatus.STARTING
            self._mark_protocol_starting_locked(session, protocol)
            return session

    @staticmethod
    async def _clear_persisted_final_status(
        container_id: str,
    ) -> None:
        """清除恢复窗口内的旧终态。"""
        async with session_scope() as db_session:
            repository = ContainerRepository(db_session)
            row = await repository.get(container_id)
            if row is None or row.deleted_at is not None:
                return
            if row.git_fin_status is None:
                return
            if not await repository.clear_git_fin_status_for_recovery(container_id):
                raise GitSessionEndedError("Git 初始化会话无法恢复")

    async def set_temporary_credential(
        self,
        service_id: str,
        operator_user_id: str,
        credential: GitCredential,
    ) -> GitInitializationSession:
        """将非持久化凭证保存到当前资源的进程内存会话。"""
        resource = await self.resolve_service_resource(service_id, operator_user_id)
        session = resource.session
        if session is None:
            raise GitSessionEndedError("Git 初始化会话已结束")
        validate_credential(session.service_user, credential)
        with self._lock:
            if session.ended or session.suspended:
                raise GitSessionEndedError("Git 初始化会话已结束")
            session.clear_temporary_credential()
            session.temporary_git_username = credential.git_username
            session.temporary_git_email = credential.git_email
            session.temporary_git_password = credential.git_password
            session.temporary_type = credential.type
            session.credential_available = True
            session.credential_claimed = False
            if session.git_status in (
                GitStatus.CREDENTIAL_REQUIRED,
                GitStatus.CREDENTIAL_REJECTED,
            ):
                session.git_status = GitStatus.PROCESSING
            return session

    async def stage_persistent_credential(
        self,
        service_id: str,
        operator_user_id: str,
        credential: GitCredential,
    ) -> GitInitializationSession:
        """Keep a requested persistent credential in memory until Git succeeds."""
        resource = await self.resolve_service_resource(service_id, operator_user_id)
        session = resource.session
        if session is None:
            raise GitSessionEndedError("Git 初始化会话已结束")
        validate_credential(session.service_user, credential)
        with self._lock:
            if session.ended or session.suspended:
                raise GitSessionEndedError("Git 初始化会话已结束")
            session.clear_temporary_credential()
            session.staged_persistent_credential = credential
            session.credential_available = True
            session.credential_claimed = False
            if session.git_status in (
                GitStatus.CREDENTIAL_REQUIRED,
                GitStatus.CREDENTIAL_REJECTED,
            ):
                session.git_status = GitStatus.PROCESSING
            return session

    async def get_staged_persistent_credential(
        self,
        service_id: str,
        operator_user_id: str,
    ) -> Optional[GitCredential]:
        """Return the unverified credential that can be persisted on success."""
        resource = await self.resolve_service_resource(service_id, operator_user_id)
        session = resource.session
        if session is None:
            return None
        with self._lock:
            if session.ended or session.suspended:
                return None
            return session.staged_persistent_credential

    async def claim_temporary_credential(
        self,
        service_id: str,
        operator_user_id: str,
    ) -> GitCredential:
        """Atomically claim a staged or temporary credential."""
        resource = await self.resolve_service_resource(service_id, operator_user_id)
        session = resource.session
        if session is None:
            raise GitCredentialUnavailableError("当前资源没有临时凭证")
        with self._lock:
            if session.ended or session.suspended:
                raise GitSessionEndedError("Git 初始化会话已结束")
            if not session.credential_available:
                if session.credential_claimed:
                    raise GitCredentialAlreadyClaimedError(session.git_status.value)
                raise GitCredentialUnavailableError("当前没有可领取的 Git 凭证")
            if session.staged_persistent_credential is not None:
                credential = session.staged_persistent_credential
                session.credential_available = False
                session.credential_claimed = True
                return credential
            temporary_type = session.temporary_type
            temporary_git_username = session.temporary_git_username
            temporary_git_email = session.temporary_git_email
            temporary_git_password = session.temporary_git_password
            if (
                temporary_type is None
                or temporary_git_username is None
                or temporary_git_email is None
                or temporary_git_password is None
            ):
                session.clear_temporary_credential()
                raise GitCredentialUnavailableError("当前临时 Git 凭证数据无效")
            credential = GitCredential(
                type=temporary_type,
                git_username=temporary_git_username,
                git_email=temporary_git_email,
                git_password=temporary_git_password,
            )
            session.clear_temporary_credential(claimed=True)
            return credential

    def end_session(
        self,
        service_id: str,
        *,
        final_status: Optional[str | GitFinalStatus | GitStatus] = None,
    ) -> None:
        """清除会话敏感数据并移除活跃映射；数据库最终写入由 C53.9 负责。"""
        service_id = _require_id(service_id, "service_id")
        final_git_status: Optional[GitStatus] = None
        if final_status is not None:
            try:
                final_git_status = GitStatus(coerce_git_final_status(final_status).value)
            except (TypeError, ValueError) as exc:
                raise InvalidArgumentError("Git 最终状态非法") from exc

        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is None:
                self._raise_missing_active_session(service_id)
            if session.suspended:
                raise GitSessionEndedError("Git 会话随业务删除暂停")
            if final_git_status is not None:
                session.git_status = final_git_status
            session.clear_temporary_credential()
            session.ended = True
            session.container_running.set()
            if session.service_id is not None:
                self._by_service_id.pop(session.service_id, None)
                self._remember_ended_service_session(
                    session.service_id,
                    session.service_user,
                    final_git_status,
                    session.created_at,
                    session.skip_git,
                    session.v2_starting_seen,
                    session.v3_starting_seen,
                    session.v1_starting_seen,
                    session.v1_compat_waiting_pending,
                )
            if session.container_id is not None:
                self._by_container_id.pop(session.container_id, None)

    def discard_session(self, service_id: str) -> None:
        """创建流程异常清理；不存在或已清理时保持幂等。"""
        service_id = _require_id(service_id, "service_id")
        with self._lock:
            session = self._by_service_id.get(service_id)
            if session is None:
                return
            session.clear_temporary_credential()
            session.ended = True
            session.container_running.set()
            self._by_service_id.pop(service_id, None)
            if session.container_id is not None:
                self._by_container_id.pop(session.container_id, None)
            self._remember_ended_service_session(
                service_id,
                session.service_user,
                None,
                session.created_at,
                session.skip_git,
                session.v2_starting_seen,
                session.v3_starting_seen,
                session.v1_starting_seen,
                session.v1_compat_waiting_pending,
            )

    def _remember_ended_service_session(
        self,
        service_id: str,
        service_user: str,
        final_status: Optional[GitStatus],
        created_at: datetime,
        skip_git: bool,
        v2_starting_seen: bool,
        v3_starting_seen: bool,
        v1_starting_seen: bool,
        v1_compat_waiting_pending: bool,
    ) -> None:
        if service_id in self._ended_service_sessions:
            return
        self._ended_service_sessions[service_id] = (
            service_user,
            final_status,
            created_at,
            skip_git,
            v2_starting_seen,
            v3_starting_seen,
            v1_starting_seen,
            v1_compat_waiting_pending,
        )
        self._ended_service_order.append(service_id)
        scanned = 0
        while (
            len(self._ended_service_order) > _ENDED_SERVICE_ID_LIMIT
            and scanned < len(self._ended_service_order)
        ):
            oldest = self._ended_service_order[0]
            ended = self._ended_service_sessions.get(oldest)
            if ended is not None and _within_starting_recovery_window(ended[2]):
                self._ended_service_order.rotate(-1)
                scanned += 1
                continue
            self._ended_service_order.popleft()
            self._ended_service_sessions.pop(oldest, None)
            scanned = 0

    def _forget_ended_service_session(self, service_id: str) -> None:
        """移除一次已验证可恢复的非终态会话 tombstone。"""
        self._ended_service_sessions.pop(service_id, None)
        try:
            self._ended_service_order.remove(service_id)
        except ValueError:
            pass

    def _raise_missing_active_session(self, service_id: str) -> NoReturn:
        if service_id in self._ended_service_sessions:
            raise GitSessionEndedError("Git 初始化会话已结束")
        raise GitResourceNotFoundError("Git service_id 不存在")


_git_session_store = GitSessionStore()


def get_git_session_store() -> GitSessionStore:
    """返回进程级 Git 会话存储单例。"""
    return _git_session_store


def _require_id(value: Optional[str], field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidArgumentError(f"{field_name} 不能为空")
    return value.strip()


def _require_operator_user_id(value: Optional[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        raise UnauthorizedError("缺少 X-Operator-User-ID")
    return value.strip()


def _ensure_user_match(expected_user_id: str, operator_user_id: str) -> None:
    ensure_user_not_blacklisted(expected_user_id)
    if expected_user_id != operator_user_id:
        raise GitResourceUserMismatchError("Git 资源不属于当前用户")


def _parse_created_at(value: Optional[str]) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise GitSessionEndedError("Git 初始化会话无法恢复")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise GitSessionEndedError("Git 初始化会话无法恢复") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _within_starting_recovery_window(value: datetime | str | None) -> bool:
    try:
        created_at = _parse_created_at(value) if isinstance(value, str) else value
    except GitSessionEndedError:
        return False
    if created_at is None:
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - created_at
    return timedelta(0) <= age <= _STARTING_RECOVERY_WINDOW
