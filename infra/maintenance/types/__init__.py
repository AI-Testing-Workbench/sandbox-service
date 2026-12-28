"""
显式注册维护类型。
"""

from infra.maintenance.base import MaintenanceType
from infra.maintenance.types.api_maintenance import ApiMaintenanceType


def register_type(registry: dict[str, MaintenanceType], implementation: MaintenanceType) -> None:
    key = implementation.type_name
    if key in registry:
        raise RuntimeError(f"重复维护类型标识: {key}")
    registry[key] = implementation


REGISTRY: dict[str, MaintenanceType] = {}
register_type(REGISTRY, ApiMaintenanceType())
