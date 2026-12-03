"""A plain-Python agent consumes instructions without any framework adapter.

This script is self-contained (core package only) so it also runs in the container image.
"""

import asyncio
import json

from skill_manager import (
    BuildBundleRequest,
    RegisterSkillRequest,
    Skill,
    SkillManager,
    SkillMetadata,
)


async def main() -> None:
    async with SkillManager() as manager:
        await manager.register_skill(
            RegisterSkillRequest(
                skill=Skill(
                    metadata=SkillMetadata(
                        name="summarize-ticket",
                        version="1.0.0",
                        description="Apply the summarize-ticket procedure.",
                    ),
                    instructions=("Use only the supplied facts.", "Remove personal information."),
                )
            )
        )
        bundle = await manager.build_bundle(BuildBundleRequest(skills=("summarize-ticket",)))
        system_prompt = "\n".join(bundle.instructions)
        print("\n--- Plain Python agent context ---")
        print(json.dumps({"system": system_prompt, "task": "Summarize ticket #42"}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
