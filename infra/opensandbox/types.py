"""
OpenSandbox 集成层数据模型（v4 §8）。

本层透传 SDK 原始运行状态；业务状态映射（`pending` / `running` / `stopped` / `failed` /
`unknown`）
由应用层/Scheduler 完成（v4 §8.3）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

__all__ = [
    "SandboxStatus",
    "SandboxEndpoint",
    "SandboxMetrics",
    "SandboxRuntimeSnapshot",
    "CreatedSandbox",
    "SandboxVolume",
]


@dataclass(frozen=True)
class SandboxStatus:
    """容器运行状态（SDK 原始语义，v4 §8.3）。"""

    #: 官方状态：PENDING / RUNNING / PAUSING / PAUSED / RESUMING /
    #: STOPPING / TERMINATED / FAILED；兼容旧后端 EXITED / STOPPED / DEAD。
    state: str
    reason: Optional[str] = None
    message: Optional[str] = None
    #: 状态最近一次变更时间（ISO 8601，含时区）
    transitioned_at: Optional[str] = None


@dataclass(frozen=True)
class SandboxEndpoint:
    """容器外部访问端点（v4 §8.2 Get Endpoint）。"""

    endpoint: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SandboxMetrics:
    """容器资源使用率（CPU/内存均为百分比，范围通常为 0 到 100）。"""

    cpu_usage: float
    memory_usage: float


@dataclass(frozen=True)
class SandboxRuntimeSnapshot:
    """Runtime fields fetched through one OpenSandbox management service."""

    status: SandboxStatus
    endpoints: dict[int, SandboxEndpoint] = field(default_factory=dict)
    endpoint_errors: dict[int, Exception] = field(default_factory=dict)
    metrics: Optional[SandboxMetrics] = None


@dataclass(frozen=True)
class CreatedSandbox:
    """创建容器返回结果（v4 §11.1）。"""

    container_id: str


@dataclass(frozen=True)
class SandboxVolume:
    """应用层传入的 PVC 挂载描述，由 OpenSandbox 客户端转换为 SDK Volume。"""

    name: str
    mount_path: str
    claim_name: str
    sub_path: Optional[str] = None
    read_only: bool = False
