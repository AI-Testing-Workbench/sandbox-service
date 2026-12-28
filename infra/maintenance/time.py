"""
维护时间解析及北京时间工具。
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from config import Constants
from domain.errors import InvalidArgumentError

TIMEZONE = ZoneInfo(Constants.TIMEZONE.value)


def now() -> datetime:
    return datetime.now(TIMEZONE)


def parse_iso(value: object) -> datetime:
    if not isinstance(value, str):
        raise InvalidArgumentError("维护时间必须是带时区的 ISO 8601 字符串")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidArgumentError("维护时间不是合法的 ISO 8601 时间") from exc
    if parsed.tzinfo is None:
        raise InvalidArgumentError("维护时间必须包含时区偏移")
    return parsed
