"""Refresh an external catalog and schedule managed background refreshes."""

from __future__ import annotations

import asyncio

from _shared import show
from refresh_engine import (
    DiscoveryResult,
    PlanAction,
    RefreshEngine,
    RefreshEngineConfig,
    RefreshMode,
    RefreshRequest,
    Resource,
    ResourceSnapshot,
    ResourceSource,
)

from skill_manager import ScheduleRefreshRequest, SkillManager, SkillManagerSetup


class CatalogResources(ResourceSource):
    async def discover(self) -> DiscoveryResult:
        return DiscoveryResult([Resource("skills")])

    async def snapshot(self, resource: Resource) -> ResourceSnapshot:
        return ResourceSnapshot(resource.resource_id, content={"catalog_version": 1})


async def apply_refresh(
    resource: Resource,
    snapshot: ResourceSnapshot | None,
    action: PlanAction,
    request: RefreshRequest,
) -> None:
    show("Catalog refreshed", {"resource": resource.resource_id})


async def main() -> None:
    engine = RefreshEngine(RefreshEngineConfig(source=CatalogResources(), operation=apply_refresh))
    try:
        async with SkillManager(SkillManagerSetup(refresh_engine=engine)) as manager:
            result = await manager.refresh(RefreshRequest(mode=RefreshMode.FULL))
            show("Refresh status", result.status.value if result is not None else "source-only")
            await manager.schedule_refresh(ScheduleRefreshRequest(interval=3600))
    finally:
        await engine.close()


if __name__ == "__main__":
    asyncio.run(main())
