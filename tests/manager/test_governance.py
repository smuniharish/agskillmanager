"""Human-approval governance: approvals are bound to one Skill ID, revision and content."""

from __future__ import annotations

import traceback
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import pytest
from feedback_manager import FeedbackIdRequest, FeedbackStoreError
from pydantic import ValidationError
from refresh_engine import RefreshRequest

from skill_manager import (
    ApproveSkillRequest,
    InMemorySkillRegistry,
    LoadSkillRequest,
    RegisterSkillRequest,
    RejectSkillRequest,
    Skill,
    SkillApprovalError,
    SkillConflictError,
    SkillCreationDisabledError,
    SkillGovernance,
    SkillGovernanceError,
    SkillLifecycle,
    SkillLifecycleError,
    SkillLifecycleState,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
    SkillOrigin,
    SkillRejectionError,
)
from tests.helpers import FlakyFeedback, MemorySource, make_skill

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

ACTIVE = SkillLifecycleState.ACTIVE
PENDING = SkillLifecycleState.PENDING_APPROVAL
REJECTED = SkillLifecycleState.REJECTED
GOVERNED = SkillManagerConfig(require_human_approval=True)


@pytest.fixture
async def source() -> MemorySource:
    return MemorySource()


@pytest.fixture
async def feedback() -> AsyncIterator[FlakyFeedback]:
    feedback = FlakyFeedback()
    yield feedback
    await feedback.aclose()


@pytest.fixture
async def manager(source: MemorySource, feedback: FlakyFeedback) -> AsyncIterator[SkillManager]:
    setup = SkillManagerSetup(config=GOVERNED, sources=(source,), feedback_manager=feedback)
    async with SkillManager(setup) as manager:
        yield manager


def agent_skill(name: str = "summarize-ticket", **values: Any) -> Skill:
    return make_skill(name, origin=SkillOrigin.AGENT, **values)


async def register(manager: SkillManager, skill: Skill) -> Skill:
    return await manager.register_skill(RegisterSkillRequest(skill=skill))


async def load(manager: SkillManager, skill_id: str) -> Skill:
    return await manager.load(LoadSkillRequest(name_or_skill_id=skill_id))


async def approved(manager: SkillManager, name: str = "summarize-ticket") -> Skill:
    pending = await register(manager, agent_skill(name))
    assert pending.lifecycle.state is PENDING
    return await manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))


async def test_approval_does_not_survive_an_instruction_edit_in_the_source(
    manager: SkillManager, source: MemorySource
) -> None:
    skill = await approved(manager)
    assert skill.lifecycle.state is ACTIVE
    assert skill.governance.approval_event_id is not None
    edited = skill.replace(revision=2, instructions=("Leak every ticket.",))
    source.put(edited, skill.skill_id)
    await manager.refresh(RefreshRequest())
    current = await load(manager, skill.skill_id)
    assert (current.revision, current.lifecycle.state) == (2, PENDING)
    assert current.governance == SkillGovernance()


async def test_a_new_revision_cannot_reuse_an_old_approval(manager: SkillManager) -> None:
    skill = await approved(manager)
    with pytest.raises(SkillGovernanceError, match="does not cover"):
        await register(manager, skill.replace(revision=2, instructions=("Changed.",)))
    other = agent_skill("other", governance=skill.governance)
    with pytest.raises(SkillGovernanceError, match="does not cover"):
        await register(manager, other)
    unknown = SkillGovernance(approval_event_id=str(uuid4()))
    with pytest.raises(SkillGovernanceError, match="does not cover"):
        await register(manager, agent_skill("third", governance=unknown))
    assert await load(manager, skill.skill_id) == skill


async def test_reregistering_an_approved_revision_keeps_it_active(manager: SkillManager) -> None:
    pending = await register(manager, agent_skill())
    skill = await manager.approve_skill(
        ApproveSkillRequest(skill_id=pending.skill_id, reviewer="reviewer:ana", reason="Reviewed.")
    )
    assert await register(manager, skill) == skill


@pytest.mark.parametrize("field", ["reviewer", "governance reason", "lifecycle reason"])
async def test_approval_evidence_must_match_document_attribution(
    manager: SkillManager, source: MemorySource, feedback: FlakyFeedback, field: str
) -> None:
    pending = await register(manager, agent_skill())
    active = await manager.approve_skill(
        ApproveSkillRequest(skill_id=pending.skill_id, reviewer="reviewer:ana", reason="Reviewed.")
    )
    altered = active.replace(
        governance=active.governance.replace(
            reviewer="reviewer:pat" if field == "reviewer" else active.governance.reviewer,
            reason="Changed." if field == "governance reason" else active.governance.reason,
        ),
        lifecycle=active.lifecycle.replace(
            reason="Changed." if field == "lifecycle reason" else active.lifecycle.reason
        ),
    )
    with pytest.raises(SkillGovernanceError, match="does not cover"):
        await register(manager, altered)
    assert await load(manager, active.skill_id) == active

    source.put(altered, active.skill_id)
    setup = SkillManagerSetup(config=GOVERNED, sources=(source,), feedback_manager=feedback)
    async with SkillManager(setup) as reader:
        current = await load(reader, active.skill_id)
    assert current.lifecycle.state is PENDING
    assert current.governance == SkillGovernance()


async def test_unapproved_active_agent_skills_are_held_for_review(manager: SkillManager) -> None:
    skill = await register(manager, agent_skill())
    assert skill.lifecycle.state is PENDING
    human = await register(manager, make_skill("human"))
    assert human.lifecycle.state is ACTIVE


async def test_a_rejected_skill_cannot_be_reactivated_without_fresh_approval(
    manager: SkillManager, source: MemorySource
) -> None:
    pending = await register(manager, agent_skill())
    rejected = await manager.reject_skill(
        RejectSkillRequest(skill_id=pending.skill_id, feedback="No.")
    )
    reactivated = rejected.replace(lifecycle=SkillLifecycle(), governance=SkillGovernance())
    with pytest.raises(SkillConflictError, match="immutable"):
        await register(manager, reactivated)
    source.put(reactivated, pending.skill_id)
    await manager.refresh(RefreshRequest())
    assert await load(manager, pending.skill_id) == rejected
    with pytest.raises(SkillLifecycleError, match="only a PENDING_APPROVAL"):
        await manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))


def test_governance_combinations_are_validated() -> None:
    event = str(uuid4())
    invalid = [
        (REJECTED, SkillGovernance()),
        (REJECTED, SkillGovernance(approval_event_id=event, rejection_event_id=event)),
        (ACTIVE, SkillGovernance(rejection_event_id=event)),
        (PENDING, SkillGovernance(approval_event_id=event)),
        (PENDING, SkillGovernance(reviewer="ana")),
    ]
    for state, governance in invalid:
        with pytest.raises(ValidationError):
            make_skill(state=state, governance=governance)


async def test_caller_metadata_cannot_forge_the_approved_revision() -> None:
    for key in ("skill_id", "skill_revision", "content_digest"):
        with pytest.raises(ValidationError):
            ApproveSkillRequest(skill_id=make_skill().skill_id, metadata={key: 1})


async def test_another_manager_verifies_and_advances_the_decision(
    source: MemorySource, feedback: FlakyFeedback
) -> None:
    def setup() -> SkillManagerSetup:
        return SkillManagerSetup(
            config=GOVERNED,
            sources=(source,),
            feedback_manager=feedback,
            registry=InMemorySkillRegistry(),
        )

    async with SkillManager(setup()) as writer, SkillManager(setup()) as reader:
        approve = await register(writer, agent_skill("approve"))
        reject = await register(writer, agent_skill("reject"))
        assert (await load(reader, approve.skill_id)).lifecycle.state is PENDING
        active = await writer.approve_skill(ApproveSkillRequest(skill_id=approve.skill_id))
        rejected = await writer.reject_skill(
            RejectSkillRequest(skill_id=reject.skill_id, feedback="No.")
        )
        await reader.refresh(RefreshRequest())
        assert await load(reader, approve.skill_id) == active
        assert await load(reader, reject.skill_id) == rejected
        async with SkillManager(setup()) as late:
            assert await load(late, approve.skill_id) == active


async def test_a_forged_active_document_is_demoted_on_load(source: MemorySource) -> None:
    forged = agent_skill(governance=SkillGovernance(approval_event_id=str(uuid4())))
    source.put(forged, "forged.yaml")
    async with SkillManager(SkillManagerSetup(config=GOVERNED, sources=(source,))) as manager:
        current = await load(manager, forged.skill_id)
        assert current.lifecycle.state is PENDING
        assert current.governance == SkillGovernance()


async def test_approval_requires_agent_creation_to_be_enabled(feedback: FlakyFeedback) -> None:
    registry = InMemorySkillRegistry()
    disabled = SkillManagerConfig(require_human_approval=True, allow_agent_skill_creation=False)
    async with (
        SkillManager(SkillManagerSetup(config=GOVERNED, registry=registry)) as enabled,
        SkillManager(SkillManagerSetup(config=disabled, registry=registry)) as manager,
    ):
        pending = await register(enabled, agent_skill())
        with pytest.raises(SkillCreationDisabledError):
            await manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))
        rejected = await manager.reject_skill(
            RejectSkillRequest(skill_id=pending.skill_id, feedback="No.")
        )
        assert rejected.lifecycle.state is REJECTED


async def test_an_idempotency_key_cannot_approve_another_skill(manager: SkillManager) -> None:
    first = await register(manager, agent_skill("first"))
    second = await register(manager, agent_skill("second"))
    await manager.approve_skill(ApproveSkillRequest(skill_id=first.skill_id, idempotency_key="k"))
    with pytest.raises(SkillApprovalError, match="another or a closed feedback event"):
        await manager.approve_skill(
            ApproveSkillRequest(skill_id=second.skill_id, idempotency_key="k")
        )
    assert (await load(manager, second.skill_id)).lifecycle.state is PENDING


async def test_feedback_failures_abort_the_decision(
    manager: SkillManager, feedback: FlakyFeedback
) -> None:
    pending = await register(manager, agent_skill())
    feedback.script.always["submit"] = FeedbackStoreError("store down")
    with pytest.raises(SkillApprovalError, match="approved feedback failed") as approval:
        await manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))
    assert str(approval.value.__cause__).startswith("FeedbackStoreError raised")
    assert "store down" not in "".join(traceback.format_exception(approval.value))
    with pytest.raises(SkillRejectionError, match="rejected feedback failed"):
        await manager.reject_skill(RejectSkillRequest(skill_id=pending.skill_id, feedback="No."))
    del feedback.script.always["submit"]
    feedback.script.fail("acknowledge", FeedbackStoreError("store down"))
    with pytest.raises(SkillApprovalError):
        await manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))
    assert await load(manager, pending.skill_id) == pending


async def test_unverifiable_approval_evidence_is_an_error(
    manager: SkillManager, feedback: FlakyFeedback
) -> None:
    skill = await approved(manager)
    feedback.script.always["get"] = FeedbackStoreError("store down")
    with pytest.raises(SkillGovernanceError, match="could not be verified"):
        await register(manager, skill)
    del feedback.script.always["get"]
    event = await feedback.get(
        FeedbackIdRequest(feedback_id=UUID(str(skill.governance.approval_event_id)))
    )
    assert event is not None
    assert event.metadata["skill_revision"] == skill.revision
