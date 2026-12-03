"""Copyable framework-free integration."""

import asyncio

from skill_manager import (
    BuildBundleRequest,
    RegisterSkillRequest,
    Skill,
    SkillManager,
    SkillMetadata,
)


async def main() -> None:
    async with SkillManager() as manager:
        skill = await manager.register_skill(
            RegisterSkillRequest(
                skill=Skill(
                    metadata=SkillMetadata(
                        name="review-ticket", version="1.0.0", description="Review support tickets."
                    ),
                    instructions=("Use verified facts.", "Remove personal information."),
                )
            )
        )
        bundle = await manager.build_bundle(BuildBundleRequest(skills=(skill,)))
        print("\n".join(bundle.instructions))


if __name__ == "__main__":
    asyncio.run(main())
