"""
维护规则持久化仓储。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from infra.orm import MaintenanceRow


class MaintenanceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, rule_id: int) -> MaintenanceRow | None:
        return await self._session.get(MaintenanceRow, rule_id)

    async def list_all(self) -> list[MaintenanceRow]:
        return list(
            await self._session.scalars(
                select(MaintenanceRow).order_by(MaintenanceRow.maintenance_id.asc())
            )
        )

    def add(self, row: MaintenanceRow) -> None:
        self._session.add(row)

    async def delete(self, row: MaintenanceRow) -> None:
        await self._session.delete(row)
