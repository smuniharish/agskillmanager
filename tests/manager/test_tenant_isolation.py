"""Feedback returned by a store cannot bypass SkillManager's review boundaries."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from feedback_manager import (
    CloseFeedbackRequest,
    ExecutionContext,
    FeedbackCategory,
    FeedbackEvent,
    FeedbackManager,
    FeedbackQuery,
    FeedbackSource,
    FeedbackStatus,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)

from skill_manager import (
    ApproveSkillRequest,
    GenerateSkillRequest,
    LoadSkillRequest,
    RegisterSkillRequest,
    RejectSkillRequest,
    Skill,
    SkillApprovalError,
    SkillLifecycleError,
    SkillLifecycleState,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
    SkillRejectionError,
)
from tests.helpers import StaticGenerator, make_skill

if TYPE_CHECKING:
    from collections.abc import Sequence


class RecordingFeedback(FeedbackManager):
    """A real feedback manager that remembers every query it answers."""

    def __init__(self, *, ignore_scope: bool = False) -> None:
        super().__init__()
        self.queries: list[FeedbackQuery] = []
        self.ignore_scope = ignore_scope

    async def query(self, query: FeedbackQuery | None = None) -> Sequence[FeedbackEvent]:
        assert query is not None
        self.queries.append(query)
        if self.ignore_scope:
            query = dataclasses.replace(query, tenant_id=None, unscoped_only=False)
        return await super().query(query)

    def rejection_queries(self) -> list[FeedbackQuery]:
        return [
            query
            for query in self.queries
            if query.category == FeedbackCategory.REJECTION
            and query.status is FeedbackStatus.REJECTED
        ]


class NoncompliantFeedback(FeedbackManager):
    """Return scripted events without honoring the caller's tenant or query."""

    submitted_event: FeedbackEvent | None = None
    query_events: tuple[FeedbackEvent, ...] | None = None

    async def submit(self, request: SubmitFeedbackRequest) -> FeedbackEvent:
        if self.submitted_event is not None:
            return self.submitted_event
        return await super().submit(request)

    async def query(self, query: FeedbackQuery | None = None) -> Sequence[FeedbackEvent]:
        if self.query_events is not None:
            return self.query_events
        return await super().query(query)


def context(tenant: str | None) -> ExecutionContext | None:
    return None if tenant is None else ExecutionContext(tenant_id=tenant)


async def reject_as(feedback: FeedbackManager, skill: Skill, tenant: str | None, text: str) -> None:
    """Record a closed rejection of ``skill`` in ``tenant`` directly in feedback-manager."""
    event = await feedback.submit(
        SubmitFeedbackRequest(
            source=FeedbackSource.HUMAN,
            category=FeedbackCategory.REJECTION,
            target=FeedbackTarget(type=FeedbackTargetType("skill"), id=skill.skill_id),
            payload={"decision": "rejected", "feedback": text, "reviewer": f"{tenant}-reviewer"},
            metadata={"tenant_note": text, "skill_id": skill.skill_id},
            execution_context=context(tenant),
        )
    )
    await feedback.reject(CloseFeedbackRequest(feedback_id=event.feedback_id, reason=text))


async def rejected_draft(
    manager: SkillManager, generator: StaticGenerator, tenant: str | None
) -> Skill:
    draft = await manager.generate_skill(GenerateSkillRequest(generator=generator, input="x"))
    return await manager.reject_skill(
        RejectSkillRequest(
            skill_id=draft.skill_id,
            feedback=f"{tenant} first",
            reviewer=f"{tenant}-reviewer",
            metadata={"tenant_note": f"{tenant} first"},
            execution_context=context(tenant),
        )
    )


def manager_with(feedback: FeedbackManager, limit: int = 10) -> SkillManager:
    config = SkillManagerConfig(require_human_approval=True, feedback_context_limit=limit)
    return SkillManager(SkillManagerSetup(config=config, feedback_manager=feedback))


async def keyed_decision(
    manager: SkillManager, pending: Skill, tenant: str | None, *, approve: bool
) -> Skill:
    if approve:
        return await manager.approve_skill(
            ApproveSkillRequest(
                skill_id=pending.skill_id,
                reviewer="reviewer",
                reason="Reviewed",
                execution_context=context(tenant),
                idempotency_key="review-1",
            )
        )
    return await manager.reject_skill(
        RejectSkillRequest(
            skill_id=pending.skill_id,
            reviewer="reviewer",
            feedback="Reviewed",
            execution_context=context(tenant),
            idempotency_key="review-1",
        )
    )


@pytest.mark.parametrize("approve", [True, False], ids=["approve", "reject"])
@pytest.mark.parametrize(
    ("tenant", "event_tenant"),
    [("acme", "globex"), ("acme", None), (None, "acme")],
    ids=["other-tenant", "unscoped-event", "unscoped-request"],
)
async def test_keyed_decisions_refuse_a_submission_from_outside_the_tenant(
    tenant: str | None, event_tenant: str | None, *, approve: bool
) -> None:
    feedback = NoncompliantFeedback()
    async with manager_with(feedback) as manager:
        pending = await manager.register_skill(
            RegisterSkillRequest(skill=make_skill(state=SkillLifecycleState.PENDING_APPROVAL))
        )
        decision = "approved" if approve else "rejected"
        feedback.submitted_event = await feedback.submit(
            SubmitFeedbackRequest(
                source=FeedbackSource.HUMAN,
                category=FeedbackCategory.APPROVAL if approve else FeedbackCategory.REJECTION,
                target=FeedbackTarget(type=FeedbackTargetType("skill"), id=pending.skill_id),
                payload={"decision": decision, "feedback": "Reviewed", "reviewer": "reviewer"},
                metadata={
                    "skill_id": pending.skill_id,
                    "skill_revision": pending.revision,
                    "content_digest": pending.content_digest,
                },
                execution_context=context(event_tenant),
                idempotency_key="review-1",
            )
        )
        with pytest.raises(SkillApprovalError if approve else SkillRejectionError, match="tenant"):
            await keyed_decision(manager, pending, tenant, approve=approve)
        assert await manager.load(LoadSkillRequest(name_or_skill_id=pending.skill_id)) == pending
        (stored,) = await feedback.query()
        assert stored == feedback.submitted_event
    await feedback.aclose()


@pytest.mark.parametrize("approve", [True, False], ids=["approve", "reject"])
async def test_keyed_replay_requires_the_tenant_even_when_the_recorded_id_matches(
    *, approve: bool
) -> None:
    feedback = NoncompliantFeedback()
    async with manager_with(feedback) as manager:
        pending = await manager.register_skill(
            RegisterSkillRequest(skill=make_skill(state=SkillLifecycleState.PENDING_APPROVAL))
        )

        decided = await keyed_decision(manager, pending, "acme", approve=approve)
        (event,) = await feedback.query()
        feedback.query_events = ()
        with pytest.raises(SkillLifecycleError, match="only a PENDING_APPROVAL Skill"):
            await keyed_decision(manager, pending, "acme", approve=approve)
        feedback.query_events = (event,)
        for tenant in ("globex", None):
            with pytest.raises(
                SkillApprovalError if approve else SkillRejectionError, match="tenant"
            ):
                await keyed_decision(manager, pending, tenant, approve=approve)
        assert await keyed_decision(manager, pending, "acme", approve=approve) == decided
        assert list(await FeedbackManager.query(feedback)) == [event]
    await feedback.aclose()


async def test_generation_filters_a_mixed_rejection_query_result(
    caplog: pytest.LogCaptureFixture,
) -> None:
    feedback = NoncompliantFeedback()
    generator = StaticGenerator(make_skill())
    async with manager_with(feedback, limit=2) as manager:
        parent = await rejected_draft(manager, generator, "acme")
        await reject_as(feedback, parent, "acme", "latest")
        latest, earlier = await feedback.query(FeedbackQuery(newest_first=True))
        feedback.query_events = (
            latest.model_copy(update={"execution_context": context("globex")}),
            latest.model_copy(update={"target": latest.target.model_copy(update={"id": "other"})}),
            latest.model_copy(
                update={"target": FeedbackTarget(type=FeedbackTargetType.RUN, id=parent.skill_id)}
            ),
            latest.model_copy(update={"category": FeedbackCategory.COMMENT}),
            latest.model_copy(update={"status": FeedbackStatus.RECEIVED}),
            latest.model_copy(update={"source": FeedbackSource.AGENT}),
            latest.model_copy(update={"payload": "not a feedback payload"}),
            latest.model_copy(
                update={"target": FeedbackTarget.model_construct(type=latest.target.type)}
            ),
            Mock(),
            latest,
            earlier,
            earlier,
        )
        await manager.generate_skill(
            GenerateSkillRequest(
                generator=generator,
                input="revise",
                parent_skill_id=parent.skill_id,
                execution_context=context("acme"),
            )
        )
    await feedback.aclose()
    assert [item.payload["feedback"] for item in generator.requests[-1].feedback] == [
        "latest",
        "acme first",
    ]
    assert caplog.messages.count("skill_rejection_feedback_invalid") == 3


@pytest.mark.parametrize("ignore_scope", [False, True], ids=["scoped-store", "unscoped-store"])
@pytest.mark.parametrize("tenant", ["acme", "globex", None])
async def test_a_revision_sees_only_its_own_tenants_rejections(
    tenant: str | None, *, ignore_scope: bool
) -> None:
    feedback = RecordingFeedback(ignore_scope=ignore_scope)
    generator = StaticGenerator(make_skill())
    async with manager_with(feedback) as manager:
        parent = await rejected_draft(manager, generator, "acme")
        await reject_as(feedback, parent, "globex", "globex second")
        await reject_as(feedback, parent, None, "None second")
        await reject_as(feedback, parent, "acme", "acme second")
        await manager.generate_skill(
            GenerateSkillRequest(
                generator=generator,
                input="y",
                parent_skill_id=parent.skill_id,
                execution_context=context(tenant),
            )
        )

    request = generator.requests[-1]
    assert request.execution_context == context(tenant)
    expected = {
        "acme": ["acme second", "acme first"],
        "globex": ["globex second"],
        None: ["None second"],
    }[tenant]
    assert [item.payload["feedback"] for item in request.feedback] == expected
    assert {item.payload["reviewer"] for item in request.feedback} == {f"{tenant}-reviewer"}
    assert {item.metadata["tenant_note"] for item in request.feedback} == set(expected)
    query = feedback.rejection_queries()[-1]
    assert (query.tenant_id, query.unscoped_only) == (tenant, tenant is None)
    assert (query.target_id, query.newest_first, query.limit) == (parent.skill_id, True, 10)


async def test_the_limit_applies_within_the_tenant() -> None:
    feedback = RecordingFeedback()
    generator = StaticGenerator(make_skill())
    async with manager_with(feedback, limit=2) as manager:
        parent = await rejected_draft(manager, generator, "acme")
        for index in range(1, 4):
            await reject_as(feedback, parent, "globex", f"globex {index}")
            await reject_as(feedback, parent, "acme", f"acme {index}")
            await reject_as(feedback, parent, None, f"unscoped {index}")
        for tenant, expected in (
            ("acme", ["acme 3", "acme 2"]),
            ("globex", ["globex 3", "globex 2"]),
            (None, ["unscoped 3", "unscoped 2"]),
        ):
            await manager.generate_skill(
                GenerateSkillRequest(
                    generator=generator,
                    input="y",
                    parent_skill_id=parent.skill_id,
                    execution_context=context(tenant),
                )
            )
            assert [item.payload["feedback"] for item in generator.requests[-1].feedback] == (
                expected
            )


async def test_feedback_of_other_tenants_is_left_untouched() -> None:
    feedback = RecordingFeedback()
    generator = StaticGenerator(make_skill())
    async with manager_with(feedback) as manager:
        parent = await rejected_draft(manager, generator, "acme")
        await reject_as(feedback, parent, "globex", "globex second")
        before = await FeedbackManager.query(feedback, FeedbackQuery())
        await manager.generate_skill(
            GenerateSkillRequest(
                generator=generator,
                input="y",
                parent_skill_id=parent.skill_id,
                execution_context=context("acme"),
            )
        )
        after = await FeedbackManager.query(feedback, FeedbackQuery())
    assert [(event.feedback_id, event.status) for event in after] == [
        (event.feedback_id, event.status) for event in before
    ]
