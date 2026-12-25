"""
白名单用户管理应用层（v4 §12）。

- 数据保存于 `whitelist_users` 表，仅业务字段 `user_id`；管理 API 通过本模块复用这些能力。
- `is_whitelisted` 同时识别 `admin_users` 中的用户；管理员用户不复制到白名单表，但同样跳过创建约束。
"""

from __future__ import annotations

from application.blacklist import ensure_user_not_blacklisted
from config import Constants
from domain.errors import InvalidArgumentError, UserNotFoundError
from infra.db import session_scope
from infra.repositories import AdminUserRepository, WhitelistUserRepository

__all__ = [
    "add_user",
    "remove_user",
    "list_users",
    "list_users_with_limits",
    "set_container_limit",
    "get_creation_policy",
    "is_whitelisted",
]


async def add_user(user_id: str, container_limit: int | None = None) -> bool:
    """新增白名单用户；已存在（含本事务待提交）返回 False。"""
    _validate(user_id)
    limit = (
        Constants.WHITELIST_USER_DEFAULT_CONTAINER_LIMIT.value
        if container_limit is None
        else container_limit
    )
    _validate_container_limit(limit)
    ensure_user_not_blacklisted(user_id)
    async with session_scope() as session:
        repo = WhitelistUserRepository(session)
        if await repo.exists(user_id):
            return False
        return repo.add(user_id, limit)


async def remove_user(user_id: str) -> None:
    """删除白名单用户；用户不存在时抛出 404。"""
    _validate(user_id)
    ensure_user_not_blacklisted(user_id)
    async with session_scope() as session:
        repo = WhitelistUserRepository(session)
        if not await repo.exists(user_id):
            raise UserNotFoundError("用户不存在")
        await repo.delete(user_id)


async def list_users() -> list[str]:
    """列出全部白名单用户 ID。"""
    async with session_scope() as session:
        rows = await WhitelistUserRepository(session).list_all()
        return [row.user_id for row in rows]


async def list_users_with_limits() -> list[tuple[str, int]]:
    """列出显式白名单用户及各自的个人创建额度。"""
    async with session_scope() as session:
        rows = await WhitelistUserRepository(session).list_all()
        return [(row.user_id, row.container_limit) for row in rows]


async def set_container_limit(user_id: str, container_limit: int) -> None:
    """更新显式白名单用户的个人创建额度。"""
    _validate(user_id)
    _validate_container_limit(container_limit)
    ensure_user_not_blacklisted(user_id)
    async with session_scope() as session:
        updated = await WhitelistUserRepository(session).set_container_limit(
            user_id, container_limit
        )
        if not updated:
            raise UserNotFoundError("用户不在白名单中")


async def get_creation_policy(user_id: str) -> tuple[bool, int | None]:
    """返回管理员身份及显式白名单用户的个人创建额度。"""
    async with session_scope() as session:
        if await AdminUserRepository(session).exists(user_id):
            return True, None
        row = await WhitelistUserRepository(session).get(user_id)
        if row is not None:
            return False, row.container_limit
        return False, None


async def is_whitelisted(user_id: str) -> bool:
    """判断用户是否属于有效白名单（显式白名单或管理员清单）。"""
    async with session_scope() as session:
        if await WhitelistUserRepository(session).exists(user_id):
            return True
        return await AdminUserRepository(session).exists(user_id)


def _validate(user_id: str) -> None:
    if not user_id or not user_id.strip():
        raise InvalidArgumentError("用户 ID 不能为空")


def _validate_container_limit(container_limit: int) -> None:
    if (
        isinstance(container_limit, bool)
        or not isinstance(container_limit, int)
        or container_limit < 0
    ):
        raise InvalidArgumentError("白名单个人容器创建额度必须为非负整数")
