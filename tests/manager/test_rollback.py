"""Compensation, cancellation, concurrency and shutdown of manager mutations."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from feedback_manager import FeedbackManager, FeedbackStatus, FeedbackStoreError

from skill_manager import (
    ApproveSkillRequest,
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
    SkillManagerSetup,
    SkillNotFoundError,
    SkillQuery,
    SkillRejectionError,
    SkillRollbackError,
    dump_skill_yaml,
)
from tests.helpers import FlakyFeedback, FlakyRegistry, MemorySource, make_skill

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

PENDING = SkillLifecycleState.PENDING_APPROVAL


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

    async def current(self, skill_id: str) -> Skill:
        return await self.manager.load(LoadSkillRequest(name_or_skill_id=skill_id))

    async def events(self) -> list[FeedbackStatus]:
        return [event.status for event in await self.feedback.query()]


@pytest.fixture
async def harness() -> AsyncIterator[Harness]:
    harness = Harness()
    yield harness
    await harness.manager.aclose()
    await harness.feedback.aclose()


async def test_a_failed_catalog_write_restores_the_previous_document(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    original = dict(harness.source.documents)
    harness.registry.script.fail("put", RuntimeError("catalog down"))
    with pytest.raises(RuntimeError, match="catalog down"):
        await harness.register(skill.replace(revision=2, instructions=("Revised.",)))
    assert harness.source.documents == original
    assert await harness.current(skill.skill_id) == skill


async def test_a_failed_catalog_write_deletes_a_new_document(harness: Harness) -> None:
    harness.registry.script.fail("put", RuntimeError("catalog down"))
    with pytest.raises(RuntimeError, match="catalog down"):
        await harness.register(make_skill())
    assert harness.source.documents == {}
    assert await harness.registry.all(SkillQuery()) == ()


async def test_a_failed_compensation_reports_both_errors(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    original = RuntimeError("catalog down")
    harness.registry.script.fail("put", original)
    harness.source.script.fail("save", None, OSError("disk full"))
    with pytest.raises(SkillRollbackError) as caught:
        await harness.register(skill.replace(revision=2, instructions=("Revised.",)))
    assert caught.value.exceptions[0] is original
    assert isinstance(caught.value.exceptions[1], OSError)


async def test_a_failed_document_delete_restores_the_catalog(harness: Harness) -> None:
    skill = await harness.register(make_skill())
    harness.source.script.fail("delete", OSError("locked"))
    with pytest.raises(OSError, match="locked"):
        await harness.manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    assert await harness.current(skill.skill_id) == skill
    assert skill.skill_id in harness.source.documents

    harness.source.script.fail("delete", OSError("locked"))
    harness.registry.script.fail("put", RuntimeError("catalog down"))
    with pytest.raises(SkillRollbackError) as caught:
        await harness.manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    assert isinstance(caught.value.exceptions[0], OSError)


async def test_a_failed_lifecycle_save_reverts_and_rejects_the_event(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.source.script.fail("save", OSError("disk full"))
    with pytest.raises(SkillApprovalError, match="could not be approved") as caught:
        await harness.manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))
    assert isinstance(caught.value.__cause__, OSError)
    assert await harness.current(pending.skill_id) == pending
    assert harness.source.documents[pending.skill_id] == dump_skill_yaml(pending)
    assert await harness.events() == [FeedbackStatus.REJECTED]


async def test_a_failed_lifecycle_revert_is_a_rollback_error(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.source.script.fail("save", OSError("disk full"))
    harness.registry.script.fail("replace_lifecycle", None, RuntimeError("catalog down"))
    with pytest.raises(SkillRollbackError) as caught:
        await harness.manager.reject_skill(
            RejectSkillRequest(skill_id=pending.skill_id, feedback="No.")
        )
    assert isinstance(caught.value.exceptions[0], OSError)
    assert await harness.events() == [FeedbackStatus.REJECTED]


async def test_an_unrejectable_event_is_a_rollback_error(harness: Harness) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.source.script.fail("save", OSError("disk full"))
    harness.feedback.script.fail("reject", FeedbackStoreError("store down"))
    with pytest.raises(SkillRollbackError) as caught:
        await harness.manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))
    assert isinstance(caught.value.exceptions[0], OSError)
    assert isinstance(caught.value.exceptions[1], FeedbackStoreError)
    assert await harness.current(pending.skill_id) == pending


@pytest.mark.parametrize(("approve", "operation"), [(True, "resolve"), (False, "reject")])
async def test_an_unclosed_event_returns_the_skill_to_review(
    harness: Harness, approve: bool, operation: str
) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.feedback.script.fail(operation, FeedbackStoreError("store down"))
    if approve:
        decision = harness.manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))
    else:
        decision = harness.manager.reject_skill(
            RejectSkillRequest(skill_id=pending.skill_id, feedback="No.")
        )
    error = SkillApprovalError if approve else SkillRejectionError
    with pytest.raises(error, match="was not closed"):
        await decision
    assert await harness.current(pending.skill_id) == pending
    assert harness.source.documents[pending.skill_id] == dump_skill_yaml(pending)


async def test_an_unclosed_event_that_cannot_be_reverted_is_a_rollback_error(
    harness: Harness,
) -> None:
    pending = await harness.register(make_skill(state=PENDING))
    harness.feedback.script.fail("resolve", FeedbackStoreError("store down"))
    harness.registry.script.fail("replace_lifecycle", None, RuntimeError("catalog down"))
    with pytest.raises(SkillRollbackError) as caught:
        await harness.manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))
    assert isinstance(caught.value.exceptions[0], FeedbackStoreError)


async def test_cancelled_mutations_finish_consistently(harness: Harness) -> None:
    harness.source.save_gate = gate = asyncio.Event()
    task = asyncio.create_task(harness.register(make_skill(state=PENDING)))
    await harness.source.save_started.wait()
    task.cancel()
    await asyncio.sleep(0)
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    (stored,) = await harness.registry.all(SkillQuery())
    assert harness.source.documents == {stored.skill_id: dump_skill_yaml(stored)}

    harness.source.save_started.clear()
    harness.source.save_gate = gate = asyncio.Event()
    task = asyncio.create_task(
        harness.manager.approve_skill(ApproveSkillRequest(skill_id=stored.skill_id))
    )
    await harness.source.save_started.wait()
    task.cancel()
    await asyncio.sleep(0)
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    (active,) = await harness.registry.all(SkillQuery())
    assert active.lifecycle.state is SkillLifecycleState.ACTIVE
    assert harness.source.documents == {active.skill_id: dump_skill_yaml(active)}
    assert await harness.events() == [FeedbackStatus.RESOLVED]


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
    harness.source.save_gate = gate = asyncio.Event()
    task = asyncio.create_task(harness.register(make_skill()))
    await harness.source.save_started.wait()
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

    async def fail(self: object) -> None:
        closed.append(type(self).__name__)
        raise RuntimeError(type(self).__name__)

    async def record(self: object) -> None:
        closed.append(type(self).__name__)

    monkeypatch.setattr(RetrievalLoomDiscoveryProvider, "aclose", fail)
    monkeypatch.setattr(FeedbackManager, "aclose", record)
    monkeypatch.setattr(InMemorySkillRegistry, "aclose", fail)
    manager = SkillManager()
    with pytest.raises(ExceptionGroup) as caught:
        await manager.aclose()
    assert sorted(closed) == [
        "FeedbackManager",
        "InMemorySkillRegistry",
        "RetrievalLoomDiscoveryProvider",
    ]
    assert sorted(str(error) for error in caught.value.exceptions) == [
        "InMemorySkillRegistry",
        "RetrievalLoomDiscoveryProvider",
    ]
    await manager.aclose()
    assert len(closed) == 3
