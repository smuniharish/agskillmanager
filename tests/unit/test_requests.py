from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from skill_manager import (
    ApproveSkillRequest,
    BuildBundleRequest,
    DiscoverSkillsRequest,
    LifecycleTransition,
    LoadSkillRequest,
    RegisterSkillRequest,
    RejectSkillRequest,
    ResolveDependenciesRequest,
    ScheduleRefreshRequest,
    SkillDiscoveryFilters,
    SkillLifecycleState,
    SkillOrigin,
    SkillQuery,
)
from tests.helpers import make_skill

SECRET = "hunter2-very-secret"


def test_load_request_accepts_ids_or_names() -> None:
    skill = make_skill()
    assert LoadSkillRequest(name_or_skill_id=skill.skill_id).version is None
    assert LoadSkillRequest(name_or_skill_id="a", version="1.0").version == "1.0"
    for values in (
        {"name_or_skill_id": "sk_bad"},
        {"name_or_skill_id": skill.skill_id, "version": "1"},
        {"name_or_skill_id": "Bad Name"},
    ):
        with pytest.raises(ValidationError):
            LoadSkillRequest.model_validate(values)


def test_query_and_filters_match() -> None:
    skill = make_skill(version="1.0", tags=("ops",), capabilities=("search",))
    assert SkillQuery().matches(skill)
    assert not SkillQuery(states=frozenset({SkillLifecycleState.REJECTED})).matches(skill)
    assert not SkillQuery(origins=frozenset({SkillOrigin.AGENT})).matches(skill)
    assert SkillDiscoveryFilters(
        name=skill.metadata.name, version="1.0.0", tag="ops", capability="search"
    ).matches(skill)
    for filters in (
        SkillDiscoveryFilters(name="other"),
        SkillDiscoveryFilters(version="2"),
        SkillDiscoveryFilters(tag="dev"),
        SkillDiscoveryFilters(capability="write"),
    ):
        assert not filters.matches(skill)
    pending = make_skill(state=SkillLifecycleState.PENDING_APPROVAL)
    assert not DiscoverSkillsRequest(query="").matches(pending)
    with pytest.raises(ValidationError):
        DiscoverSkillsRequest(query="x", top_k=1001)  # pyrefly: ignore[bad-argument-type]


@pytest.mark.parametrize(
    "metadata",
    [
        {"nested": [[{"api_key": SECRET}]]},
        {"outer": {"inner": {"Authorization": SECRET}}},
        {"skill_revision": 1},
        {"content_digest": SECRET},
        {"skill_id": SECRET},
    ],
)
def test_review_metadata_rejects_secrets_and_reserved_keys(metadata: dict[str, object]) -> None:
    skill_id = make_skill().skill_id
    for build in (
        lambda: ApproveSkillRequest(skill_id=skill_id, metadata=metadata),  # pyrefly: ignore[bad-argument-type]
        lambda: RejectSkillRequest(skill_id=skill_id, feedback="no", metadata=metadata),  # pyrefly: ignore[bad-argument-type]
    ):
        with pytest.raises(ValidationError) as caught:
            build()
        assert SECRET not in str(caught.value)
        assert SECRET not in repr(caught.value.errors(include_input=False))


def test_review_metadata_is_frozen_and_rejects_cycles() -> None:
    skill_id = make_skill().skill_id
    request = ApproveSkillRequest(skill_id=skill_id, metadata={"ticket": {"ids": [1, 2]}})
    with pytest.raises(TypeError):
        request.metadata["ticket"] = 3  # pyrefly: ignore[unsupported-operation]
    with pytest.raises(TypeError):
        request.metadata["ticket"]["ids"] = ()  # pyrefly: ignore[unsupported-operation]
    assert request.model_dump(mode="json")["metadata"] == {"ticket": {"ids": [1, 2]}}
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    with pytest.raises(ValidationError, match="cycles"):
        ApproveSkillRequest(skill_id=skill_id, metadata=cyclic)  # pyrefly: ignore[bad-argument-type]


def test_register_request_revalidates_constructed_skills() -> None:
    skill = make_skill()
    broken = skill.model_copy(update={"revision": 0})
    with pytest.raises(ValidationError):
        RegisterSkillRequest(skill=broken)
    with pytest.raises(ValidationError):
        RegisterSkillRequest(skill=skill, source_id="bad id")


def test_lifecycle_transition_keeps_content() -> None:
    skill = make_skill(state=SkillLifecycleState.PENDING_APPROVAL)
    current = skill.replace(lifecycle=skill.lifecycle.replace(state=SkillLifecycleState.ACTIVE))
    assert LifecycleTransition(previous=skill, current=current).current is not None
    with pytest.raises(ValidationError, match="only lifecycle"):
        LifecycleTransition(previous=skill, current=current.replace(revision=2))


def test_bundle_request_validation() -> None:
    assert BuildBundleRequest(skills=("a",), metadata={"team": "ops"}).metadata == {"team": "ops"}
    for values in (
        {"skills": ()},
        {"skills": ("a",), "metadata": {"root_skill_ids": "x"}},
        {"skills": ("a",), "metadata": {"token": "x"}},
    ):
        with pytest.raises(ValidationError):
            BuildBundleRequest.model_validate(values)


@pytest.mark.parametrize("interval", [0, -1, math.inf, math.nan])
def test_schedule_interval_must_be_positive_and_finite(interval: float) -> None:
    with pytest.raises(ValidationError):
        ScheduleRefreshRequest(interval=interval)


def test_resolve_request_requires_distinct_active_roots() -> None:
    skill = make_skill()
    with pytest.raises(ValidationError, match="distinct"):
        ResolveDependenciesRequest(roots=(skill, skill), catalog=())
    pending = make_skill(state=SkillLifecycleState.PENDING_APPROVAL)
    with pytest.raises(ValidationError, match="ACTIVE"):
        ResolveDependenciesRequest(roots=(pending,), catalog=())
    with pytest.raises(ValidationError):
        ResolveDependenciesRequest(roots=(skill,), catalog=(), max_steps=0)  # pyrefly: ignore[bad-argument-type]
