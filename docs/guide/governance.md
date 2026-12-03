# Governance and feedback

Enable `require_human_approval=True` wherever model-generated instructions require
review. Implement the async `SkillGenerator` ABC, or install the `langchain` extra
and construct
`XStructuredSkillGenerator(XStructuredSkillGeneratorConfig(runnable=model, repair=..., options={...}))`.

```python
from skill_manager import (
    ApproveSkillRequest,
    GenerateSkillRequest,
    RejectSkillRequest,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
)


async def review(generator):
    setup = SkillManagerSetup(config=SkillManagerConfig(require_human_approval=True))
    async with SkillManager(setup) as manager:
        candidate = await manager.generate_skill(
            GenerateSkillRequest(generator=generator, input="Summarize safely")
        )
        await manager.reject_skill(
            RejectSkillRequest(skill_id=candidate.skill_id, feedback="Add privacy instructions.")
        )
        revised = await manager.generate_skill(
            GenerateSkillRequest(
                generator=generator,
                input="Apply the review",
                parent_skill_id=candidate.skill_id,
            )
        )
        return await manager.approve_skill(
            ApproveSkillRequest(skill_id=revised.skill_id, reviewer="reviewer:ana")
        )
```

`ApproveSkillRequest` and `RejectSkillRequest` also accept `metadata`, a
feedback-manager `ExecutionContext` (`execution_context=`) and an
`idempotency_key` that deduplicates the submitted feedback event; approvals take an
optional `reason`. `list_pending_skills()` returns the review queue.

Pending revisions stay in the registry, not the Skill source, until approved.
Rejected revisions remain inspectable and cannot be removed through `remove_skill`.
Regeneration receives the parent and rejections, increments revision and records lineage.

Review uses feedback-manager: submit and handle feedback, persist the lifecycle,
then close feedback. Failure to close restores the previous lifecycle. Persistence
failures raise explicit errors. These are compensating writes, not a distributed transaction.

For restart-safe review, inject both a durable `SkillRegistry` and a durable
feedback store. An active agent Skill loaded from a source is held for review
unless its approval event is resolved in that feedback manager.

Reviewer metadata is not authentication. Enforce authorization before calling
approval APIs. Credential-like metadata keys are rejected recursively with
`pydantic.ValidationError` when the request is built; never put
secrets in feedback text or instructions.
