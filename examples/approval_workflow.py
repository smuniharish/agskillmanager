"""Generate, reject, improve, approve and inspect a revision lineage."""

import asyncio

from _shared import SampleGenerator, show

from skill_manager import (
    ApproveSkillRequest,
    GenerateSkillRequest,
    RejectSkillRequest,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
)


async def main() -> None:
    setup = SkillManagerSetup(config=SkillManagerConfig(require_human_approval=True))
    async with SkillManager(setup) as manager:
        pending = await manager.generate_skill(
            GenerateSkillRequest(generator=SampleGenerator(), input="Summarize safely")
        )
        await manager.reject_skill(
            RejectSkillRequest(skill_id=pending.skill_id, feedback="Include a privacy check.")
        )
        revised = await manager.generate_skill(
            GenerateSkillRequest(
                generator=SampleGenerator(),
                input="Apply reviewer feedback",
                parent_skill_id=pending.skill_id,
            )
        )
        approved = await manager.approve_skill(
            ApproveSkillRequest(skill_id=revised.skill_id, reviewer="example-reviewer")
        )
        show(
            "Approved revision",
            {
                "revision": approved.revision,
                "state": approved.lifecycle.state.value,
                "parents": approved.provenance.parent_skill_ids,
            },
        )


if __name__ == "__main__":
    asyncio.run(main())
