"""Compensation, fault injection, cancellation, concurrency and shutdown of mutations.

Every injected failure carries a secret, which must never reach the caller's
error message, and every test checks both stores after the failure.
"""

from __future__ import annotations

import asyncio
import traceback
from typing import TYPE_CHECKING

import pytest
from feedback_manager import ExecutionContext, FeedbackManager, FeedbackStatus, FeedbackStoreError

from skill_manager import (
    ApproveSkillRequest,
    DiscoverSkillsRequest,
    InMemorySkillRegistry,
    LoadSkillRequest,
    RegisterSkillRequest,
    RejectSkillRequest,
    RemoveSkillRequest,
    RetrievalLoomDiscoveryProvider,
    Skill,
    SkillApprovalError,
    SkillConflictError,
    SkillLifecycleState,
    SkillManager,
    SkillManagerClosedError,
    SkillManagerError,
    SkillManagerSetup,
    SkillNotFoundError,
    SkillQuery,
    SkillRef,
    SkillRejectionError,
    SkillRollbackError,
    api,
    dump_skill_yaml,
)
from skill_manager._redaction import public_error
from skill_manager.sources import SaveSkillDocumentRequest, StoredSkillDocument
from tests.helpers import FlakyFeedback, FlakyRegistry, MemorySource, make_skill

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Coroutine
    from typing import Any

PENDING = SkillLifecycleState.PENDING_APPROVAL
ACTIVE = SkillLifecycleState.ACTIVE
REJECTED = SkillLifecycleState.REJECTED
SECRET = "postgresql://admin:hunter2@db"


def boom() -> OSError:
    return OSError(f"cannot reach {SECRET}")


class Harness:
    def __init__(self) -> None:
        self.source = MemorySource()
        self.registry = FlakyRegistry()
        self.feedback = FlakyFeedback()
        self.manager = SkillManager(
            SkillManagerSetup(
                sources=(self.source,), registry=self.registry, feedback_manager=self.feedback
            )
        )

    async def register(self, skill: Skill) -> Skill:
        return await self.manager.register_skill(RegisterSkillRequest(skill=skill))

    async def stored(self, skill_id: str) -> Skill | None:
        try:
            return await self.registry.inner.get(SkillRef(skill_id=skill_id))
        except SkillNotFoundError:
            return None

    async def assert_state(self, skill: Skill | None, skill_id: str) -> None:
        """Assert both stores hold exactly ``skill``, or neither holds the Skill."""
        assert await self.stored(skill_id) == skill
        expected = {} if skill is None else {skill_id: dump_skill_yaml(skill)}
        assert self.source.documents == expected

    async def events(self) -> list[FeedbackStatus]:
        return [event.status for event in await FeedbackManager.query(self.feedback)]

    def approve(self, skill: Skill, key: str | None = None) -> Coroutine[Any, Any, Skill]:
        return self.manager.approve_skill(
            ApproveSkillRequest(skill_id=skill.skill_id, idempotency_key=key)
        )

    def reject(self, skill: Skill, key: str | None = None) -> Coroutine[Any, Any, Skill]:
        return self.manager.reject_skill(
            RejectSkillRequest(skill_id=skill.skill_id, feedback="No.", idempotency_key=key)
        )


@pytest.fixture
async def harness() -> AsyncIterator[Harness]:
    harness = Harness()
    yield harness
    await harness.manager.aclose()
    await harness.feedback.aclose()


def rendered(error: BaseException) -> str:
    """Return everything a caller can print about ``error``, chain and members included."""
    return "".join(traceback.format_exception(error)) + repr(error) + repr(error.args)


def assert_withheld(error: BaseException, original: type[BaseException]) -> None:
    """Assert a sanitized error: the original type is named, no secret appears anywhere."""
    text = rendered(error)
    assert SECRET not in text
    assert f"{original.__name__} raised by an injected component or library" in text


def revised(skill: Skill) -> Skill:
    return skill.replace(revision=2, instructions=("Revised.",))


# Registration


@pytest.mark.parametrize(
    "stage",
    ["get", "check_put", "read", "save", "saved", "put"],
    ids=lambda stage: f"fails-at-{stage}",
)
async def test_a_failed_update_leaves_both_stores_unchanged(harness: Harness, stage: str) -> None:
    skill = await harness.register(make_skill())
    script = (
        harness.source.script if stage in {"read", "save", "saved"} else harness.registry.script
    )
    script.fail(stage, boom())
    with pytest.raises(SkillManagerError) as caught:
        await harness.register(revised(skill))
    assert_withheld(caught.value, OSError)
    await harness.assert_state(skill, skill.skill_id)


@pytest.mark.parametrize("stage", ["save", "saved", "put"], ids=lambda s: f"fails-at-{s}")
async def test_a_failed_creation_leaves_both_stores_empty(harness: Harness, stage: str) -> None:
    skill = make_skill()
    script = harness.registry.script if stage == "put" else harness.source.script
    script.fail(stage, boom())
    with pytest.raises(SkillManagerError):
        await harness.register(skill)
    await harness.assert_state(None, skill.skill_id)


async def test_a_registry_write_applied_despite_an_error_completes(harness: Harness) -> None:
    skill = make_skill()
    harness.registry.script.fail("put:after", boom())
    assert await harness.register(skill) == skill
    await harness.assert_state(skill, skill.skill_id)


async def test_a_failed_compensation_reports_both_errors_sanitized(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    harness.registry.script.fail("put", boom())
    harness.source.script.fail("save", None, RuntimeError(SECRET))
    with pytest.raises(SkillRollbackError) as caught:
        await harness.register(revised(skill))
    first, second = caught.value.exceptions
    assert_withheld(first, OSError)
    assert_withheld(second, RuntimeError)
    # The rollback failed, so the new document remains for the operator to reconcile.
    assert harness.source.documents == {skill.skill_id: dump_skill_yaml(revised(skill))}
    assert await harness.stored(skill.skill_id) == skill


async def test_an_unreadable_registry_outcome_is_a_rollback_error(harness: Harness) -> None:
    skill = make_skill()
    harness.registry.script.fail("put", boom())
    harness.registry.script.fail("get", None, RuntimeError(SECRET))
    with pytest.raises(SkillRollbackError) as caught:
        await harness.register(skill)
    assert_withheld(caught.value.exceptions[0], OSError)
    assert_withheld(caught.value.exceptions[1], RuntimeError)


async def test_a_document_changed_outside_the_manager_is_a_conflict(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    harness.source.documents[skill.skill_id] = dump_skill_yaml(revised(skill))
    with pytest.raises(SkillConflictError, match="changed outside this manager; call refresh"):
        await harness.register(skill.replace(revision=3, instructions=("Mine.",)))
    del harness.source.documents[skill.skill_id]
    with pytest.raises(SkillConflictError, match="removed outside this manager"):
        await harness.manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    assert await harness.stored(skill.skill_id) == skill


async def test_a_source_conflict_changes_nothing(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    harness.source.script.fail("save", SkillConflictError("raced"))
    with pytest.raises(SkillConflictError):
        await harness.register(revised(skill))
    assert harness.source.script.calls.count("save") == 2
    await harness.assert_state(skill, skill.skill_id)


# Removal


@pytest.mark.parametrize(
    "stage", ["read", "delete", "deleted", "remove"], ids=lambda s: f"fails-at-{s}"
)
async def test_a_failed_removal_keeps_both_stores(harness: Harness, stage: str) -> None:
    skill = await harness.register(make_skill())
    script = harness.registry.script if stage == "remove" else harness.source.script
    script.fail(stage, boom())
    with pytest.raises(SkillManagerError) as caught:
        await harness.manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    assert_withheld(caught.value, OSError)
    await harness.assert_state(skill, skill.skill_id)


async def test_a_removal_applied_despite_an_error_completes(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    harness.registry.script.fail("remove:after", boom())
    await harness.manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    await harness.assert_state(None, skill.skill_id)


async def test_a_failed_removal_rollback_is_a_rollback_error(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    harness.registry.script.fail("remove", boom())
    harness.source.script.fail("save", RuntimeError(SECRET))
    with pytest.raises(SkillRollbackError):
        await harness.manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    assert harness.source.documents == {}
    assert await harness.stored(skill.skill_id) == skill


# Decisions: a failure before the event is closed leaves the Skill pending, the
# event open, and a retry resumes the same event.


@pytest.mark.parametrize(
    ("script", "stage"),
    [
        ("feedback", "submit"),
        ("feedback", "acknowledge"),
        ("feedback", "mark_handled"),
        ("source", "read"),
        ("registry", "replace_lifecycle"),
        ("source", "save"),
        ("source", "saved"),
        ("feedback", "resolve"),
    ],
    ids=lambda value: value if value not in {"feedback", "source", "registry"} else "",
)
@pytest.mark.parametrize("key", [None, "approve-1"], ids=["no-key", "key"])
async def test_a_failed_approval_is_resumed_by_a_retry(
    harness: Harness, script: str, stage: str, key: str | None
) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    getattr(harness, script).script.fail(stage, boom())
    with pytest.raises(SkillApprovalError) as caught:
        await harness.approve(pending, key)
    assert SECRET not in str(caught.value)
    await harness.assert_state(pending, pending.skill_id)
    approved = await harness.approve(pending, key)
    assert approved.lifecycle.state is ACTIVE
    await harness.assert_state(approved, pending.skill_id)
    assert await harness.events() == [FeedbackStatus.RESOLVED]


@pytest.mark.parametrize("stage", ["submit", "acknowledge", "mark_handled", "saved", "reject"])
@pytest.mark.parametrize("key", [None, "reject-1"], ids=["no-key", "key"])
async def test_a_failed_rejection_is_resumed_by_a_retry(
    harness: Harness, stage: str, key: str | None
) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    script = harness.source.script if stage == "saved" else harness.feedback.script
    script.fail(stage, boom())
    with pytest.raises(SkillRejectionError):
        await harness.reject(pending, key)
    await harness.assert_state(pending, pending.skill_id)
    rejected = await harness.reject(pending, key)
    assert rejected.lifecycle.state is SkillLifecycleState.REJECTED
    assert await harness.events() == [FeedbackStatus.REJECTED]


async def test_a_closed_event_is_reused_when_the_close_outcome_was_lost(
    harness: Harness,
) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.feedback.script.fail("resolve:after", FeedbackStoreError(SECRET))
    with pytest.raises(SkillApprovalError, match="a retry resumes the decision"):
        await harness.approve(pending, "approve-1")
    await harness.assert_state(pending, pending.skill_id)
    assert await harness.events() == [FeedbackStatus.RESOLVED]
    approved = await harness.approve(pending, "approve-1")
    await harness.assert_state(approved, pending.skill_id)
    assert harness.feedback.script.calls.count("resolve") == 1
    assert await harness.approve(pending, "approve-1") == approved
    with pytest.raises(SkillManagerError, match="only a PENDING_APPROVAL Skill"):
        await harness.approve(pending)


@pytest.mark.parametrize("key", [None, "decide-1"], ids=["no-key", "key"])
@pytest.mark.parametrize(
    ("decision", "close", "status", "state"),
    [
        ("approve", "resolve", FeedbackStatus.RESOLVED, ACTIVE),
        ("reject", "reject", FeedbackStatus.REJECTED, SkillLifecycleState.REJECTED),
    ],
    ids=["approval", "rejection"],
)
async def test_a_lost_decision_response_is_recovered_without_new_evidence(
    harness: Harness,
    decision: str,
    close: str,
    status: FeedbackStatus,
    state: SkillLifecycleState,
    key: str | None,
) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    decide = getattr(harness, decision)
    # The feedback store closes the event, then the response is lost.
    harness.feedback.script.fail(f"{close}:after", FeedbackStoreError(SECRET))
    with pytest.raises(SkillManagerError) as caught:
        await decide(pending, key)
    assert SECRET not in str(caught.value)
    await harness.assert_state(pending, pending.skill_id)
    assert await harness.events() == [status]
    decided = await decide(pending, key)
    assert decided.lifecycle.state is state
    await harness.assert_state(decided, pending.skill_id)
    assert await harness.events() == [status]
    # A keyed retry may resubmit; the store answers with the same event.
    assert harness.feedback.script.calls.count(close) == 1


async def test_a_closed_event_of_an_earlier_revision_is_never_reused(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.feedback.script.fail("resolve:after", FeedbackStoreError(SECRET))
    with pytest.raises(SkillApprovalError):
        await harness.approve(pending)
    revised = await harness.register(pending.replace(revision=2, instructions=("Revised.",)))
    approved = await harness.approve(revised)
    assert (approved.lifecycle.state, approved.revision) == (ACTIVE, 2)
    assert harness.feedback.script.calls.count("submit") == 2
    assert await harness.events() == [FeedbackStatus.RESOLVED, FeedbackStatus.RESOLVED]


async def test_a_closed_event_of_another_tenant_is_never_reused(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))

    def approve(tenant: str) -> Coroutine[Any, Any, Skill]:
        return harness.manager.approve_skill(
            ApproveSkillRequest(
                skill_id=pending.skill_id, execution_context=ExecutionContext(tenant_id=tenant)
            )
        )

    harness.feedback.script.fail("resolve:after", FeedbackStoreError(SECRET))
    with pytest.raises(SkillApprovalError):
        await approve("acme")
    assert (await approve("globex")).lifecycle.state is ACTIVE
    assert harness.feedback.script.calls.count("submit") == 2


async def test_a_failed_decision_rollback_is_a_rollback_error(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.source.script.fail("save", boom())
    harness.registry.script.fail("replace_lifecycle", None, RuntimeError(SECRET))
    with pytest.raises(SkillRollbackError) as caught:
        await harness.reject(pending)
    assert_withheld(caught.value.exceptions[0], OSError)
    assert_withheld(caught.value.exceptions[1], RuntimeError)

    # The reverse compare-and-swap failed, so the registry keeps the rejection.
    stored = await harness.stored(pending.skill_id)
    assert stored is not None
    assert stored.lifecycle.state is REJECTED
    other = await harness.register(make_skill("other", state=PENDING))
    harness.feedback.script.fail("resolve", FeedbackStoreError(SECRET))
    harness.registry.script.fail("replace_lifecycle", None, RuntimeError(SECRET))
    with pytest.raises(SkillRollbackError):
        await harness.approve(other)


async def test_an_applied_lifecycle_change_completes_despite_an_error(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.registry.script.fail("replace_lifecycle:after", boom())
    approved = await harness.approve(pending)
    await harness.assert_state(approved, pending.skill_id)
    assert await harness.events() == [FeedbackStatus.RESOLVED]


async def test_an_event_for_a_superseded_revision_is_cancelled(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    reached, release = harness.registry.script.pause("replace_lifecycle")
    decision = asyncio.create_task(harness.approve(pending))
    await reached.wait()
    await harness.registry.inner.put(revised(pending))
    release.set()
    with pytest.raises(SkillApprovalError) as caught:
        await decision
    assert caught.value.__cause__ is not None
    assert isinstance(caught.value.__cause__, SkillConflictError)
    assert await harness.events() == [FeedbackStatus.CANCELLED]


async def test_an_uncancellable_superseded_event_is_a_rollback_error(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    reached, release = harness.registry.script.pause("replace_lifecycle")
    harness.feedback.script.fail("cancel", FeedbackStoreError(SECRET))
    decision = asyncio.create_task(harness.approve(pending))
    await reached.wait()
    await harness.registry.inner.put(revised(pending))
    release.set()
    with pytest.raises(SkillRollbackError):
        await decision
    assert await harness.events() == [FeedbackStatus.HANDLED]


async def test_an_unreadable_registry_leaves_the_event_open(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.source.script.fail("save", boom())
    harness.registry.script.fail("get", None, RuntimeError(SECRET))
    with pytest.raises(SkillApprovalError):
        await harness.approve(pending)
    assert await harness.events() == [FeedbackStatus.HANDLED]
    assert (await harness.approve(pending)).lifecycle.state is ACTIVE


# Cancellation: a mutation always finishes or compensates before the caller's
# cancellation is delivered, wherever it arrives.


@pytest.mark.parametrize(
    ("script", "stage"),
    [
        ("registry", "check_put"),
        ("source", "read"),
        ("source", "save"),
        ("registry", "put"),
        ("registry", "put:after"),
    ],
)
async def test_a_cancelled_registration_completes(
    harness: Harness, script: str, stage: str
) -> None:
    skill = make_skill()
    reached, release = getattr(harness, script).script.pause(stage)
    task = asyncio.create_task(harness.register(skill))
    await reached.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await harness.assert_state(skill, skill.skill_id)


@pytest.mark.parametrize(
    ("script", "stage"),
    [
        ("feedback", "mark_handled"),
        ("registry", "replace_lifecycle"),
        ("source", "save"),
        ("feedback", "resolve"),
    ],
)
async def test_a_cancelled_approval_completes(harness: Harness, script: str, stage: str) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    reached, release = getattr(harness, script).script.pause(stage)
    task = asyncio.create_task(harness.approve(pending))
    await reached.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    (active,) = await harness.registry.all(SkillQuery())
    assert active.lifecycle.state is ACTIVE
    await harness.assert_state(active, pending.skill_id)
    assert await harness.events() == [FeedbackStatus.RESOLVED]


@pytest.mark.parametrize("stage", ["delete", "remove"])
async def test_a_cancelled_removal_completes(harness: Harness, stage: str) -> None:
    skill = await harness.register(make_skill())
    script = harness.registry.script if stage == "remove" else harness.source.script
    reached, release = script.pause(stage)
    task = asyncio.create_task(
        harness.manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    )
    await reached.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await harness.assert_state(None, skill.skill_id)


async def test_cancellation_raised_by_a_store_is_compensated(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    harness.source.script.fail("saved", asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await harness.register(revised(skill))
    await harness.assert_state(skill, skill.skill_id)

    harness.registry.script.fail("put:after", asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await harness.register(revised(skill))
    await harness.assert_state(revised(skill), skill.skill_id)

    harness.registry.script.fail("put", boom())
    harness.source.script.fail("save", None, asyncio.CancelledError())
    with pytest.raises(SkillRollbackError) as caught:
        await harness.register(skill.replace(revision=3, instructions=("Third.",)))
    assert isinstance(caught.value.exceptions[1].__cause__, asyncio.CancelledError)


async def test_a_cancelled_but_applied_decision_closes_its_event(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.registry.script.fail("replace_lifecycle:after", asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await harness.approve(pending)
    (active,) = await harness.registry.all(SkillQuery())
    assert active.lifecycle.state is ACTIVE
    await harness.assert_state(active, pending.skill_id)
    assert await harness.events() == [FeedbackStatus.RESOLVED]


async def test_a_cancelled_close_makes_the_skill_pending_again(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.feedback.script.fail("resolve", asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await harness.approve(pending)
    await harness.assert_state(pending, pending.skill_id)
    assert (await harness.approve(pending)).lifecycle.state is ACTIVE
    assert await harness.events() == [FeedbackStatus.RESOLVED]


async def test_a_cancelled_but_applied_removal_completes(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    harness.registry.script.fail("remove:after", asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await harness.manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    await harness.assert_state(None, skill.skill_id)


async def test_a_failed_removal_without_a_source_keeps_the_registry() -> None:
    registry = FlakyRegistry()
    async with SkillManager(SkillManagerSetup(registry=registry)) as manager:
        skill = await manager.register_skill(RegisterSkillRequest(skill=make_skill()))
        registry.script.fail("remove", boom())
        with pytest.raises(SkillManagerError):
            await manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
        assert await registry.inner.get(SkillRef(skill_id=skill.skill_id)) == skill


async def test_a_registry_write_without_a_source_is_reconciled() -> None:
    registry = FlakyRegistry()
    async with SkillManager(SkillManagerSetup(registry=registry)) as manager:
        # Committed, then raised: the registration completes and is discoverable.
        applied = make_skill("applied")
        registry.script.fail("put:after", boom())
        assert await manager.register_skill(RegisterSkillRequest(skill=applied)) == applied
        found = await manager.discover(DiscoverSkillsRequest(query=""))
        assert [skill.skill_id for skill in found] == [applied.skill_id]

        # Refused without being applied: the error is raised, nothing is stored.
        refused = make_skill("refused")
        registry.script.fail("put", boom())
        with pytest.raises(SkillManagerError) as caught:
            await manager.register_skill(RegisterSkillRequest(skill=refused))
        assert_withheld(caught.value, OSError)
        assert await registry.inner.all(SkillQuery()) == (applied,)

        # The outcome cannot be read back: both failures are reported.
        unknown = make_skill("unknown")
        registry.script.fail("put", boom())
        registry.script.fail("get", None, RuntimeError(SECRET))
        with pytest.raises(SkillRollbackError) as rolled:
            await manager.register_skill(RegisterSkillRequest(skill=unknown))
        assert_withheld(rolled.value.exceptions[0], OSError)
        assert_withheld(rolled.value.exceptions[1], RuntimeError)


async def test_a_concurrent_change_during_a_failed_registry_write_is_a_conflict(
    harness: Harness,
) -> None:
    skill = await harness.register(make_skill())
    reached, release = harness.registry.script.pause("put")
    harness.registry.script.fail("put", boom())
    task = asyncio.create_task(harness.register(revised(skill)))
    await reached.wait()
    newer = skill.replace(revision=3, instructions=("Newer.",))
    await harness.registry.inner.put(newer)
    release.set()
    with pytest.raises(SkillConflictError, match="changed concurrently") as caught:
        await task
    assert SECRET not in rendered(caught.value)
    # The document is restored; the concurrent registry revision is kept.
    assert harness.source.documents == {skill.skill_id: dump_skill_yaml(skill)}
    assert await harness.stored(skill.skill_id) == newer


async def test_a_removal_with_an_unreadable_outcome_is_a_rollback_error(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    harness.registry.script.fail("remove", boom())
    # The removal reads the Skill once, then cannot read the outcome of the failed write.
    harness.registry.script.fail("get", None, RuntimeError(SECRET))
    with pytest.raises(SkillRollbackError):
        await harness.manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    # The outcome is unknown, so the deleted document is not restored blindly.
    assert harness.source.documents == {}


async def test_a_resumed_closed_decision_that_fails_again_keeps_its_event(
    harness: Harness,
) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.feedback.script.fail("resolve:after", FeedbackStoreError(SECRET))
    with pytest.raises(SkillApprovalError):
        await harness.approve(pending, "approve-1")
    harness.source.script.fail("save", boom())
    with pytest.raises(SkillApprovalError, match="could not be approved"):
        await harness.approve(pending, "approve-1")
    await harness.assert_state(pending, pending.skill_id)
    assert await harness.events() == [FeedbackStatus.RESOLVED]
    assert (await harness.approve(pending, "approve-1")).lifecycle.state is ACTIVE


async def test_a_retry_with_another_decision_submits_a_new_event(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.source.script.fail("save", boom())
    with pytest.raises(SkillRejectionError):
        await harness.reject(pending)
    rejected = await harness.manager.reject_skill(
        RejectSkillRequest(skill_id=pending.skill_id, feedback="Different reason.")
    )
    assert rejected.governance.reason == "Different reason."
    statuses = await harness.events()
    assert sorted(statuses) == sorted([FeedbackStatus.HANDLED, FeedbackStatus.REJECTED])


async def test_an_unverifiable_replay_is_reported(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    await harness.approve(pending, "approve-1")
    harness.feedback.script.fail("query", FeedbackStoreError(SECRET))
    with pytest.raises(SkillApprovalError, match="checked for a replay") as caught:
        await harness.approve(pending, "approve-1")
    assert SECRET not in str(caught.value)


async def test_only_errors_raised_by_the_package_keep_their_message() -> None:
    # Constructed, never raised by package code: the message is withheld.
    constructed = SkillConflictError(f"copied from {SECRET}")
    assert_withheld(public_error(constructed), SkillConflictError)

    async def refused() -> None:
        SaveSkillDocumentRequest(
            skill_id=make_skill().skill_id, document="new", expected="old"
        ).plan(StoredSkillDocument(content="other"))

    # A group of package errors, one of them a wrapped cancellation, is kept as is.
    with pytest.raises(SkillRollbackError) as caught:
        await api._undo(asyncio.CancelledError(), refused())
    assert public_error(caught.value) is caught.value


# Concurrency and shutdown


async def test_independent_managers_cannot_overwrite_each_other() -> None:
    source, registry = MemorySource(), FlakyRegistry()
    first = SkillManager(SkillManagerSetup(sources=(source,), registry=registry))
    second = SkillManager(SkillManagerSetup(sources=(source,), registry=registry))
    async with first, second:
        skill = await first.register_skill(RegisterSkillRequest(skill=make_skill()))
        await second.list_skills(SkillQuery())
        reached, release = source.script.pause("save")
        stale = asyncio.create_task(
            first.register_skill(RegisterSkillRequest(skill=revised(skill)))
        )
        await reached.wait()
        newer = skill.replace(revision=3, instructions=("Newer.",))
        await second.register_skill(RegisterSkillRequest(skill=newer))
        release.set()
        with pytest.raises(SkillConflictError):
            await stale
        assert source.documents == {skill.skill_id: dump_skill_yaml(newer)}
        assert await registry.get(SkillRef(skill_id=skill.skill_id)) == newer


async def test_concurrent_approve_and_remove_have_one_winner() -> None:
    registry = FlakyRegistry()
    approver = SkillManager(SkillManagerSetup(registry=registry))
    remover = SkillManager(SkillManagerSetup(registry=registry))
    async with approver, remover:
        pending = await approver.register_skill(
            RegisterSkillRequest(skill=make_skill(state=PENDING))
        )
        registry.get_barrier = 2
        outcomes = await asyncio.gather(
            approver.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id)),
            remover.remove_skill(RemoveSkillRequest(skill_id=pending.skill_id)),
            return_exceptions=True,
        )
        failures = [outcome for outcome in outcomes if isinstance(outcome, Exception)]
        assert len(failures) == 1
        stored = await registry.all(SkillQuery())
        if isinstance(outcomes[0], Exception):
            assert isinstance(outcomes[0].__cause__, SkillConflictError | SkillNotFoundError)
            assert stored == ()
        else:
            assert isinstance(outcomes[1], SkillConflictError)
            assert stored == (outcomes[0],)


async def test_aclose_waits_for_running_operations_and_is_idempotent(harness: Harness) -> None:
    reached, gate = harness.source.script.pause("save")
    task = asyncio.create_task(harness.register(make_skill()))
    await reached.wait()
    closing = asyncio.create_task(harness.manager.aclose())
    await asyncio.sleep(0)
    with pytest.raises(SkillManagerClosedError):
        await harness.manager.list_skills(SkillQuery())
    assert not closing.done()
    gate.set()
    skill = await task
    await closing
    await harness.manager.aclose()
    with pytest.raises(SkillManagerClosedError):
        await harness.manager.load(LoadSkillRequest(name_or_skill_id=skill.skill_id))
    assert not harness.registry.closed
    assert not harness.feedback.closed
    assert not harness.source.closed
    assert await harness.registry.all(SkillQuery()) == (skill,)


async def test_aclose_releases_every_owned_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[str] = []
    broken = {"InMemorySkillRegistry", "RetrievalLoomDiscoveryProvider"}

    async def close(self: object) -> None:
        closed.append(type(self).__name__)
        if type(self).__name__ in broken:
            raise RuntimeError(type(self).__name__)

    monkeypatch.setattr(RetrievalLoomDiscoveryProvider, "aclose", close)
    monkeypatch.setattr(FeedbackManager, "aclose", close)
    monkeypatch.setattr(InMemorySkillRegistry, "aclose", close)
    manager = SkillManager()
    with pytest.raises(ExceptionGroup) as caught:
        await manager.aclose()
    assert sorted(closed) == [
        "FeedbackManager",
        "InMemorySkillRegistry",
        "RetrievalLoomDiscoveryProvider",
    ]
    assert (
        sorted(str(error) for error in caught.value.exceptions)
        == ["RuntimeError raised by an injected component or library; its message is withheld"] * 2
    )
    assert not any("Registry" in str(error) for error in caught.value.exceptions)
    with pytest.raises(SkillManagerClosedError):
        await manager.list_skills(SkillQuery())
    # Only the resources that failed are retried; the released ones are not closed twice.
    broken.clear()
    await manager.aclose()
    assert sorted(closed[3:]) == ["InMemorySkillRegistry", "RetrievalLoomDiscoveryProvider"]
    await manager.aclose()
    assert len(closed) == 5


async def test_a_cancelled_release_still_attempts_every_owned_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[str] = []
    entered = asyncio.Event()

    async def close(self: object) -> None:
        name = type(self).__name__
        closed.append(name)
        if name == "RetrievalLoomDiscoveryProvider" and not entered.is_set():
            entered.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(RetrievalLoomDiscoveryProvider, "aclose", close)
    monkeypatch.setattr(FeedbackManager, "aclose", close)
    monkeypatch.setattr(InMemorySkillRegistry, "aclose", close)
    manager = SkillManager()
    closer = asyncio.create_task(manager.aclose())
    await entered.wait()
    # The event loop shutting down cancels the shared cleanup itself.
    cleanup = manager._lifecycle._cleanup
    assert cleanup is not None
    cleanup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closer
    assert closed == ["RetrievalLoomDiscoveryProvider", "FeedbackManager", "InMemorySkillRegistry"]
    # Only the interrupted resource is retried.
    await manager.aclose()
    assert closed[3:] == ["RetrievalLoomDiscoveryProvider"]


async def test_a_resource_cancelling_its_own_release_is_a_retryable_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[int] = []

    async def close(_: object) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(FeedbackManager, "aclose", close)
    manager = SkillManager()
    with pytest.raises(ExceptionGroup) as caught:
        await manager.aclose()
    assert [str(error) for error in caught.value.exceptions] == [
        "releasing a resource was cancelled"
    ]
    await manager.aclose()
    assert len(attempts) == 2


async def test_a_registry_write_without_a_source_that_raises_cancellation_completes() -> None:
    registry = FlakyRegistry()
    async with SkillManager(SkillManagerSetup(registry=registry)) as manager:
        skill = make_skill()
        registry.script.fail("put:after", asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await manager.register_skill(RegisterSkillRequest(skill=skill))
        assert await registry.inner.all(SkillQuery()) == (skill,)
