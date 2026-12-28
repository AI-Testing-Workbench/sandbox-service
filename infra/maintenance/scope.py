"""
维护作用域及目标用户匹配。
"""

from domain.errors import InvalidArgumentError

SCOPES = frozenset({0, 1, 2})


def validate_scope(scope: object) -> int:
    if isinstance(scope, bool) or not isinstance(scope, int) or scope not in SCOPES:
        raise InvalidArgumentError("scope 必须为 0、1 或 2")
    return scope


def matches(scope: int, user_scope: int) -> bool:
    return scope == 2 or (scope == 1 and user_scope < 2) or (scope == 0 and user_scope == 0)
