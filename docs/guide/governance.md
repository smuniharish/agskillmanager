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
    SkillLifecycleState,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
    SkillQuery,
)

PENDING = SkillQuery(states=frozenset({SkillLifecycleState.PENDING_APPROVAL}))


async def review(generator):
    setup = SkillManagerSetup(config=SkillManagerConfig(require_human_approval=True))
    async with SkillManager(setup) as manager:
        candidate = await manager.generate_skill(
            GenerateSkillRequest(generator=generator, input="Summarize safely")
        )
        queue = await manager.list_skills(PENDING)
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
optional `reason`. The review queue is
`list_skills(SkillQuery(states=frozenset({SkillLifecycleState.PENDING_APPROVAL})))`.

## Revisions and lineage

Only a `REJECTED` Skill can be revised: `GenerateSkillRequest(parent_skill_id=...)`
passes the parent and up to `feedback_context_limit` rejections to the generator.
The result gets a **new** `skill_id`, `revision = parent.revision + 1`, origin
`AGENT` and the parent in `provenance.parent_skill_ids`. A revision is never
auto-approved because of its parent. Rejected revisions remain inspectable and
cannot be removed through `remove_skill` (`SkillLifecycleError`).

## Approval flow

An approval is bound to exactly one revision: the feedback event's metadata
records `skill_id`, `skill_revision` and `content_digest`, and the Skill stores the
event ID in `governance.approval_event_id`. These keys are reserved; request
metadata may not set them. Evidence that does not match the Skill's current ID,
revision and content digest is never accepted, so an approval cannot be reused for
changed content.

```mermaid
sequenceDiagram
    participant App as Reviewer / application
    participant M as SkillManager
    participant F as FeedbackManager
    participant R as SkillRegistry
    participant S as SkillSource
    App->>M: approve_skill(ApproveSkillRequest)
    M->>F: submit event (skill_id, revision, content_digest)
    M->>F: acknowledge and mark handled
    M->>R: replace_lifecycle(previous=PENDING, current=ACTIVE) (compare-and-swap)
    M->>S: save(ACTIVE revision)
    alt source save fails
        M->>R: restore PENDING revision
    end
    M->>F: resolve event
    alt resolving fails
        M->>R: restore PENDING revision
        M->>S: restore PENDING document
    end
    M-->>App: ACTIVE Skill (approval_event_id set)
```

Rejection follows the same steps and stores `governance.rejection_event_id`.
These are compensating writes, not a distributed transaction: if a compensation
step itself fails, the manager raises `SkillRollbackError` (see
[operations](operations.md#failures-and-compensation)).

## Persistence and restarts

Pending revisions are saved to their source, so the review queue survives a
restart. When documents are loaded, the manager re-checks every approval against
the feedback manager:

- Approval evidence that cannot be verified is stripped.
- With `require_human_approval=True`, an agent-generated `ACTIVE` Skill without
  verified approval is demoted to `PENDING_APPROVAL`.
- `REJECTED` documents are kept as they are (fail-safe), so rejection history and
  lineage are never lost.

The default `FeedbackManager` keeps events **in memory**. After a restart it cannot
verify earlier approvals, so agent `ACTIVE` Skills return to review. Inject a
`FeedbackManager` with a persistent store (and a durable registry) for
restart-safe approvals. Human-registered Skills are not affected.

Reviewer metadata is not authentication. Enforce authorization before calling
approval APIs. Credential-like keys (`api_key`, `token`, `password`,
`authorization`, `secret`, ...) are rejected at any nesting depth with
`pydantic.ValidationError` when the request is built; never put secrets in
feedback text or instructions.
