"""FileBrowser Quantum API 的基础响应类型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional

__all__ = [
    "FileBrowserCopyFailureKind",
    "FileBrowserCopyRequestItem",
    "FileBrowserCopySuccessItem",
    "FileBrowserCopyFailureItem",
    "FileBrowserCopyResult",
    "FileBrowserResource",
    "FileBrowserItem",
    "FileBrowserItems",
    "FileBrowserShare",
]


class FileBrowserCopyFailureKind(str, Enum):
    """分类复制失败，只有精确的来源缺失错误可跳过。"""

    SOURCE_MISSING = "source_missing"
    OTHER = "other"


@dataclass(frozen=True)
class FileBrowserCopyRequestItem:
    """多资源复制请求中的单个来源/目标路径对。"""

    from_source: str
    from_path: str
    to_source: str
    to_path: str


@dataclass(frozen=True)
class FileBrowserCopySuccessItem:
    """FileBrowser 确认复制成功的请求项。"""

    request: FileBrowserCopyRequestItem


@dataclass(frozen=True)
class FileBrowserCopyFailureItem:
    """FileBrowser 返回的单项复制失败及其保守分类。"""

    request: FileBrowserCopyRequestItem
    error: str
    kind: FileBrowserCopyFailureKind


@dataclass(frozen=True)
class FileBrowserCopyResult:
    """FileBrowser 多资源复制的逐项结果。"""

    status_code: int
    succeeded: tuple[FileBrowserCopySuccessItem, ...]
    failed: tuple[FileBrowserCopyFailureItem, ...]


@dataclass(frozen=True)
class FileBrowserResource:
    """`GET /api/resources` 返回的资源摘要。"""

    path: str
    resource_type: str
    name: Optional[str] = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_directory(self) -> bool:
        """判断资源是否为目录。"""
        return self.resource_type.lower() == "directory"


@dataclass(frozen=True)
class FileBrowserItem:
    """目录子项的最小信息。"""

    name: str
    resource_type: str
    path: Optional[str] = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_directory(self) -> bool:
        """判断子项是否为目录。"""
        return self.resource_type.lower() == "directory"


@dataclass(frozen=True)
class FileBrowserItems:
    """`GET /api/resources/items` 返回的目录子项。"""

    files: tuple[FileBrowserItem, ...] = ()
    folders: tuple[FileBrowserItem, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        """判断目录是否没有文件和子目录。"""
        return not self.files and not self.folders


@dataclass(frozen=True)
class FileBrowserShare:
    """`POST /api/share` 返回的分享标识。"""

    hash: str
    raw: Mapping[str, Any] = field(default_factory=dict)
