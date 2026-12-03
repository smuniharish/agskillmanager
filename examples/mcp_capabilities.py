"""Resolve a Skill's MCP requirements against a live server."""

import asyncio
import os

from _shared import sample_skill, show
from mcp_capability_router import (
    CapabilityType,
    MCPRuntime,
    RefreshServersRequest,
    RegisterServerRequest,
)

from skill_manager import (
    BuildBundleRequest,
    RegisterSkillRequest,
    SkillCapability,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
)


async def main() -> None:
    async with MCPRuntime() as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="tools",
                target=os.getenv("SKILL_MANAGER_MCP_URL", "http://127.0.0.1:8765/mcp"),
            )
        )
        await runtime.refresh(RefreshServersRequest(server_ids=("tools",)))
        setup = SkillManagerSetup(
            config=SkillManagerConfig(
                capability_type=CapabilityType.TOOL, capability_server_id="tools"
            ),
            mcp_runtime=runtime,
        )
        async with SkillManager(setup) as manager:
            skill = await manager.register_skill(
                RegisterSkillRequest(
                    skill=sample_skill(
                        capabilities=(SkillCapability(name="github.pull_request.read"),)
                    )
                )
            )
            bundle = await manager.build_bundle(BuildBundleRequest(skills=(skill,)))
            show("Resolved MCP capabilities", sorted(bundle.capabilities))


if __name__ == "__main__":
    asyncio.run(main())
