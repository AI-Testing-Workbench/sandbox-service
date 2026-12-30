"""
码云创建字段校验与历史地址拼接，不访问仓库或依赖当前 Git 工作区。
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from domain.errors import InvalidArgumentError

__all__ = [
    "normalise_gitee_url",
    "normalise_gitee_name",
    "normalise_git_branch",
    "build_gitee_repository_url",
]


def _trim(value: str | None, error: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidArgumentError("码云字段必须为字符串")
    trimmed = value.strip()
    if trimmed and re.search(r"[\x00-\x1f\x7f-\x9f]", value):
        raise InvalidArgumentError(error)
    return trimmed


def _is_scp_prefix(url: str) -> bool:
    return url[:4].lower() == "git@" and url.endswith(":")


def build_gitee_repository_url(prefix: str, user: str, repository: str) -> str:
    base = prefix if _is_scp_prefix(prefix) else f"{prefix.rstrip('/')}/"
    return f"{base}{user}/{repository}"


def normalise_gitee_url(value: str | None) -> str:
    error = "码云地址前缀格式错误"
    url = _trim(value, error)
    if not url:
        return ""
    if re.search(r"[\s\\?#<>^|%]", url):
        raise InvalidArgumentError(error)

    # SCP 的末尾冒号是路径分隔符，只把主机交给 URL 解析器。
    scp = _is_scp_prefix(url)
    try:
        parsed = urlsplit(f"//{url[4:-1]}" if scp else url)
        port = parsed.port
    except ValueError:
        raise InvalidArgumentError(error) from None
    if not (parsed.hostname or "").strip(".") or parsed.username is not None or parsed.netloc.endswith(":"):
        raise InvalidArgumentError(error)
    if scp:
        if parsed.path or port is not None:
            raise InvalidArgumentError(error)
        return url
    if parsed.scheme not in ("http", "https") or port == 0 or parsed.path not in ("", "/"):
        raise InvalidArgumentError(error)
    return url.removesuffix("/")


def normalise_gitee_name(value: str | None, *, repository: bool) -> str:
    error = "码云仓库名格式错误" if repository else "码云用户名格式错误"
    name = _trim(value, error)
    # 只用解码结果检查路径结构，不改写实际的仓库名或用户名。
    decoded = unquote(name)
    if decoded in (".", "..") or re.search(r"[/\\?#\s\x00-\x1f\x7f-\x9f]", decoded):
        raise InvalidArgumentError(error)
    if repository and decoded.lower().endswith(".git"):
        raise InvalidArgumentError("码云仓库名不能包含 .git 后缀")
    return name


def normalise_git_branch(value: str | None) -> str | None:
    if value is None:
        return None
    error = "码云分支输入错误"
    branch = _trim(value, error)
    # 按 git check-ref-format --branch 校验固定名称，不展开 @{-1} 等简写。
    if branch and (
        branch == "HEAD"
        or branch.startswith("-")
        or branch.endswith(".")
        or ".." in branch
        or "@{" in branch
        or re.search(r"[ ~^:?*\[\\]", branch)
        or any(
            not part or part.startswith(".") or part.endswith(".lock")
            for part in branch.split("/")
        )
    ):
        raise InvalidArgumentError(error)
    return branch
