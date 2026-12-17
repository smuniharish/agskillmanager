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
optional `reason`.

## Revisions and lineage

Only a `REJECTED` Skill can be revised: `GenerateSkillRequest(parent_skill_id=...)`
passes the parent and up to `feedback_context_limit` closed human rejections of
that Skill to the generator. The parent copy retains its content and lineage,
but omits the reviewer and reasons in its governance and lifecycle data.
Generators get review text only through the filtered feedback list.
Rejections are scoped by the request's `execution_context`: with a `tenant_id`, only
that tenant's rejections are passed (the limit applies within the tenant, newest
first); without one, only rejections recorded without a tenant are. The context is
also forwarded to the generator as `SkillGenerationRequest.execution_context` and
correlates the AGXAI run. The Skill catalog itself is shared, so a revision of a
Skill rejected in one tenant never receives another tenant's reviewer feedback.
Malformed feedback and events with credential-like keys in their payload or
metadata are skipped and logged without exposing the feedback. The query limit
still applies before these events are dropped.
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
changed content. The document's reviewer and approval reason must also match
what the event recorded.

```mermaid
sequenceDiagram
    participant App as Reviewer / application
    participant M as SkillManager
    participant F as FeedbackManager
    participant R as SkillRegistry
    participant S as SkillSource
    App->>M: approve_skill(ApproveSkillRequest)
    M->>F: resume the open identical event, or submit one (skill_id, revision, content_digest)
    M->>F: acknowledge (if RECEIVED), mark handled (if not yet HANDLED)
    M->>R: replace_lifecycle(previous=PENDING, current=ACTIVE) (compare-and-swap)
    M->>S: save(ACTIVE document), conditional on the PENDING document
    alt source save fails
        M->>R: swap back to PENDING
    end
    M->>F: resolve event
    alt resolving fails
        M->>R: swap back to PENDING
        M->>S: restore PENDING document
    end
    M-->>App: ACTIVE Skill (approval_event_id set)
```

Rejection follows the same steps, closes the event with `reject` and stores
`governance.rejection_event_id`. These are compensating writes, not a distributed
transaction: if a compensation step itself fails, the manager raises
`SkillRollbackError` (see [operations](operations.md#failures-and-compensation)).

## Retries and partial failures

Every step of a decision is resumable, so retrying the same request after any
failure completes the decision exactly once and never records duplicate evidence:

| Failed step | State left behind | What a retry does |
|---|---|---|
| Submit | Nothing, or an open `RECEIVED` event | Resumes the open event, or submits one |
| Acknowledge / mark handled | Open `RECEIVED`, `ACKNOWLEDGED` or `HANDLED` event; Skill pending | Finishes the remaining lifecycle steps on the same event |
| Registry or source write | Open `HANDLED` event; Skill pending (compensated) | Applies the decision with the same event |
| Resolve / reject | Open `HANDLED` event; Skill pending again (compensated) | Applies and closes the same event |
| Response lost after success | Closed event; Skill decided | With the same `idempotency_key`: returns the decided Skill |

Without an `idempotency_key`, the manager looks for the same Skill revision,
content digest, decision, reviewer and reason, preferring a closed event over an
open one. With a key, feedback-manager deduplicates the submission by that key,
and a key that belongs to an event of another Skill, revision or decision is
refused. Event reuse and keyed replay require the same tenant; requests without
a tenant can only use events without a tenant. If the pending revision
disappears for good, its open event is cancelled.

## Persistence and restarts

Pending revisions are saved to their source, so the review queue survives a
restart. When documents are loaded, the manager re-checks every approval against
the feedback manager:

- If approval evidence does not verify, the manager strips its reference,
  reviewer and reason.
- With `require_human_approval=True`, an agent-generated `ACTIVE` Skill without
  verified approval is demoted to `PENDING_APPROVAL`.
- `REJECTED` documents are kept only with verified rejection evidence: the
  `rejection_event_id` must name a closed `REJECTED`, human feedback event of the
  `rejection` category for the same Skill ID, revision and content digest, from the
  recorded reviewer. Fabricated, mismatched or incomplete evidence is never kept;
  the document is reported in `source_errors`.
- When the event is missing from the feedback store, or the store cannot be read,
  the trust policy `SkillManagerConfig.retain_unverified_rejections` decides:
  `False` (the default) excludes the document; `True` keeps it (rejection history
  survives a feedback store without the event, such as the in-memory default after
  a restart) and emits a `skill.rejection.unverified` event with the reason
  (`missing` or `unavailable`). Malformed or mismatched evidence is refused under
  both settings.

The default `FeedbackManager` keeps events **in memory**. After a restart it cannot
verify earlier approvals, so agent `ACTIVE` Skills return to review. Inject a
`FeedbackManager` with a persistent store (and a durable registry) for
restart-safe approvals. Human-registered Skills are not affected.

Reviewer metadata is not authentication. Enforce authorization before calling
approval APIs. Credential-like keys (`api_key`, `token`, `password`,
`authorization`, `secret`, ...) are rejected at any nesting depth with
`pydantic.ValidationError` when the request is built; never put secrets in
feedback text or instructions.
