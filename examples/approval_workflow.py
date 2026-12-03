"""Generate, reject, improve, approve and inspect a revision lineage."""

import asyncio

from _shared import SampleGenerator, show

from skill_manager import (
    ApproveSkillRequest,
    GenerateSkillRequest,
    RejectSkillRequest,
    SkillLifecycleState,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
    SkillQuery,
)

PENDING = SkillQuery(states=frozenset({SkillLifecycleState.PENDING_APPROVAL}))


async def main() -> None:
    setup = SkillManagerSetup(config=SkillManagerConfig(require_human_approval=True))
    async with SkillManager(setup) as manager:
        pending = await manager.generate_skill(
            GenerateSkillRequest(generator=SampleGenerator(), input="Summarize safely")
        )
        show("Review queue", [skill.skill_id for skill in await manager.list_skills(PENDING)])
        await manager.reject_skill(
            RejectSkillRequest(skill_id=pending.skill_id, feedback="Include a privacy check.")
        )
        # Only a REJECTED Skill can be revised; the revision gets a new ID and revision + 1.
        revised = await manager.generate_skill(
            GenerateSkillRequest(
                generator=SampleGenerator(),
                input="Apply reviewer feedback",
                parent_skill_id=pending.skill_id,
            )
        )
        approved = await manager.approve_skill(
            ApproveSkillRequest(
                skill_id=revised.skill_id,
                reviewer="example-reviewer",
                reason="Privacy check added.",
                idempotency_key=f"approve-{revised.skill_id}-{revised.revision}",
            )
        )
        show(
            "Approved revision",
            {
                "revision": approved.revision,
                "state": approved.lifecycle.state.value,
                "parents": approved.provenance.parent_skill_ids,
                # The approval event is bound to this skill_id, revision and content digest.
                "approval_event_id": approved.governance.approval_event_id,
                "content_digest": approved.content_digest,
            },
        )


if __name__ == "__main__":
    asyncio.run(main())
