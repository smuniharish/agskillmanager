"""A loaded REJECTED revision is kept only with a recorded human rejection of exactly it."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from feedback_manager import (
    CloseFeedbackRequest,
    FeedbackCategory,
    FeedbackIdRequest,
    FeedbackSource,
    FeedbackStoreError,
    FeedbackTarget,
    SubmitFeedbackRequest,
)
from refresh_engine import RefreshRequest

from skill_manager import (
    InMemorySkillRegistry,
    LoadSkillRequest,
    RegisterSkillRequest,
    RejectSkillRequest,
    Skill,
    SkillGovernance,
    SkillLifecycleState,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
    SkillNotFoundError,
    SkillOrigin,
    SkillSourceError,
)
from tests.helpers import FlakyFeedback, MemorySource, RecordingSink, make_skill, memory_key

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

PENDING = SkillLifecycleState.PENDING_APPROVAL
REJECTED = SkillLifecycleState.REJECTED
SECRET = "postgresql://admin:hunter2@feedback"


@pytest.fixture
async def feedback() -> AsyncIterator[FlakyFeedback]:
    feedback = FlakyFeedback()
    yield feedback
    await feedback.aclose()


async def rejected(feedback: FlakyFeedback) -> Skill:
    """Return a revision rejected by a human through a manager sharing ``feedback``."""
    async with SkillManager(SkillManagerSetup(feedback_manager=feedback)) as writer:
        pending = await writer.register_skill(
            RegisterSkillRequest(skill=make_skill(origin=SkillOrigin.AGENT, state=PENDING))
        )
        return await writer.reject_skill(
            RejectSkillRequest(skill_id=pending.skill_id, feedback="Unsafe.", reviewer="ana")
        )


async def forged_event(
    feedback: FlakyFeedback, skill: Skill, *, source: FeedbackSource, close: bool
) -> str:
    """Record an event describing a rejection of ``skill`` that a human did not make."""
    event = await feedback.submit(
        SubmitFeedbackRequest(
            source=source,
            category=FeedbackCategory.REJECTION,
            target=FeedbackTarget(type="skill", id=skill.skill_id),
            payload={"decision": "rejected", "feedback": "No.", "reviewer": "ana"},
            metadata={
                "skill_id": skill.skill_id,
                "skill_revision": skill.revision,
                "content_digest": skill.content_digest,
            },
        )
    )
    handle = FeedbackIdRequest(feedback_id=event.feedback_id)
    await feedback.acknowledge(handle)
    await feedback.mark_handled(handle)
    if close:
        await feedback.reject(CloseFeedbackRequest(feedback_id=event.feedback_id, reason="No."))
    return str(event.feedback_id)


async def loaded(
    skill: Skill, feedback: FlakyFeedback, *, retain: bool = False
) -> tuple[Skill | None, dict[str, str], RecordingSink]:
    """Load ``skill`` from a source document into a fresh manager."""
    source, sink = MemorySource(), RecordingSink()
    source.put(skill)
    setup = SkillManagerSetup(
        config=SkillManagerConfig(retain_unverified_rejections=retain),
        sources=(source,),
        registry=InMemorySkillRegistry(),
        feedback_manager=feedback,
        observability_sink=sink,
    )
    async with SkillManager(setup) as manager:
        with contextlib.suppress(SkillSourceError):
            await manager.refresh(RefreshRequest())
        try:
            found = await manager.load(LoadSkillRequest(name_or_skill_id=skill.skill_id))
        except (SkillNotFoundError, SkillSourceError):
            # A Skill whose document was refused is missing, reported by source_errors.
            found = None
        return found, dict(manager.source_errors), sink


async def test_a_recorded_rejection_is_kept(feedback: FlakyFeedback) -> None:
    skill = await rejected(feedback)
    found, errors, sink = await loaded(skill, feedback)
    assert found == skill
    assert errors == {}
    assert "skill.rejection.unverified" not in sink.names()


def governance(skill: Skill, **changes: str) -> Skill:
    return skill.replace(governance=skill.governance.replace(**changes))


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda s: s.replace(revision=2), id="wrong-revision"),
        pytest.param(lambda s: s.replace(instructions=("Changed.",)), id="wrong-digest"),
        pytest.param(lambda s: governance(s, reviewer="mallory"), id="wrong-reviewer"),
        pytest.param(
            lambda s: make_skill(
                "other", state=SkillLifecycleState.REJECTED, governance=s.governance
            ),
            id="another-skill",
        ),
    ],
)
async def test_mismatched_rejection_evidence_is_refused(
    feedback: FlakyFeedback, tamper: Callable[[Skill], Skill]
) -> None:
    skill = await rejected(feedback)
    tampered = tamper(skill)
    for retain in (False, True):
        found, errors, _ = await loaded(tampered, feedback, retain=retain)
        assert found is None
        assert "does not cover this Skill revision" in errors[memory_key(tampered.skill_id)]


@pytest.mark.parametrize(
    ("source", "close"),
    [(FeedbackSource.AGENT, True), (FeedbackSource.HUMAN, False)],
    ids=["not-human", "not-closed"],
)
async def test_an_event_that_is_not_a_human_rejection_is_refused(
    feedback: FlakyFeedback, source: FeedbackSource, close: bool
) -> None:
    skill = make_skill(state=REJECTED)
    event_id = await forged_event(feedback, skill, source=source, close=close)
    claimed = governance(skill, rejection_event_id=event_id, reviewer="ana")
    found, errors, _ = await loaded(claimed, feedback)
    assert found is None
    assert "does not cover" in errors[memory_key(claimed.skill_id)]


async def test_a_fabricated_event_id_is_refused_unless_unverified_rejections_are_retained(
    feedback: FlakyFeedback,
) -> None:
    skill = make_skill(
        state=REJECTED,
        governance=SkillGovernance(rejection_event_id=str(uuid4()), reason="No."),
    )
    found, errors, sink = await loaded(skill, feedback)
    assert found is None
    assert "is not recorded" in errors[memory_key(skill.skill_id)]

    found, errors, sink = await loaded(skill, feedback, retain=True)
    assert found == skill
    (event,) = [e for e in sink.events if e.name == "skill.rejection.unverified"]
    assert event.attributes["reason"] == "missing"


async def test_an_unavailable_feedback_store_is_reported_without_its_message(
    feedback: FlakyFeedback,
) -> None:
    skill = await rejected(feedback)
    feedback.script.always["get"] = FeedbackStoreError(SECRET)
    found, errors, _ = await loaded(skill, feedback)
    assert found is None
    error = errors[memory_key(skill.skill_id)]
    assert "rejection evidence could not be verified" in error
    assert SECRET not in error

    found, errors, sink = await loaded(skill, feedback, retain=True)
    assert found == skill
    (event,) = [e for e in sink.events if e.name == "skill.rejection.unverified"]
    assert event.attributes["reason"] == "unavailable"
