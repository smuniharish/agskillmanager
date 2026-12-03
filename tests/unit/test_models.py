from __future__ import annotations

import copy
import pickle
from datetime import datetime
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from skill_manager import (
    OptionalDependencyError,
    Skill,
    SkillCapability,
    SkillDependency,
    SkillGovernance,
    SkillLifecycle,
    SkillLifecycleState,
    SkillManagerConfig,
    SkillManagerError,
    SkillMetadata,
    SkillProvenance,
    SkillReference,
    SkillRollbackError,
)
from skill_manager import errors as errors_module
from skill_manager._frozen import FrozenDict, freeze, is_secret_key, thaw
from skill_manager._types import new_skill_id, version_key
from tests.helpers import make_skill

EVENT = str(uuid4())


def test_every_error_derives_from_the_base() -> None:
    for name in dir(errors_module):
        value = getattr(errors_module, name)
        if isinstance(value, type) and issubclass(value, Exception):
            assert issubclass(value, SkillManagerError)
    assert issubclass(OptionalDependencyError, ImportError)
    assert issubclass(SkillRollbackError, ExceptionGroup)


def test_config_bounds() -> None:
    with pytest.raises(ValidationError):
        SkillManagerConfig.model_validate({"capability_concurrency": 0})  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValidationError):
        SkillManagerConfig.model_validate({"unknown": True})


def test_skill_ids_are_ulids() -> None:
    first, second = new_skill_id(), new_skill_id()
    assert first != second
    assert len(first) == 29
    assert make_skill(skill_id=first).skill_id == first
    for bad in ("sk_short", "sk_" + "8" * 26, "sk_" + "I" * 26, "SK_" + first[3:], first.lower()):
        with pytest.raises(ValidationError, match="ULID"):
            make_skill(skill_id=bad)


def test_versions_are_normalized_and_compared_by_pep440() -> None:
    assert make_skill(version="1.0.0-RC1").metadata.version == "1.0.0rc1"
    assert version_key("1.0") == version_key("1.0.0.0") == "1"


@pytest.mark.parametrize(
    "metadata",
    [
        {"name": "Bad Name", "version": "1.0.0", "description": "x"},
        {"name": "a" * 65, "version": "1.0.0", "description": "x"},
        {"name": "ok", "version": "not a version", "description": "x"},
        {"name": "ok", "version": "1.0.0", "description": "   "},
        {"name": "ok", "version": "1.0.0", "description": "x" * 4001},
        {"name": "ok", "version": "1.0.0", "description": "bell\x07"},
        {"name": "ok", "version": "1.0.0", "description": "x", "tags": [" padded"]},
        {"name": "ok", "version": "1.0.0", "description": "x", "tags": ["bell\x07"]},
    ],
)
def test_metadata_is_validated(metadata: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SkillMetadata.model_validate(metadata)


def test_metadata_is_stripped_and_tags_deduplicated() -> None:
    metadata = SkillMetadata(name="a", version="1", description=" x ", tags=("t", "t", "u"))
    assert (metadata.description, metadata.tags) == ("x", ("t", "u"))


def test_dependency_validation() -> None:
    assert SkillDependency(name="base").version == "*"
    assert SkillDependency(name="base", version=">=1,<2").version == ">=1,<2"
    for version in ("nonsense", "", "  "):
        with pytest.raises(ValidationError):
            SkillDependency(name="base", version=version)
    with pytest.raises(ValidationError, match="use '\\*'"):
        SkillDependency(name="base", version="")
    with pytest.raises(ValidationError):
        SkillDependency(name="Base")


def test_capability_validation() -> None:
    assert SkillCapability(name="github.pull_request:read").name
    with pytest.raises(ValidationError):
        SkillCapability(name="-bad name")


@pytest.mark.parametrize(
    "path", ["/abs", "~/home", "a\\b", "a/../b", "a//b", "./a", "c:/x", "a\x00"]
)
def test_reference_paths_must_be_safe(path: str) -> None:
    with pytest.raises(ValidationError):
        SkillReference(name="doc", path=path)


def test_reference_validation() -> None:
    assert SkillReference(name="doc", path="docs/readme.md").path == "docs/readme.md"


def test_provenance_validation() -> None:
    assert SkillProvenance(source="https://example.com/skills?page=2").source
    for values in (
        {"created_at": datetime(2026, 1, 1)},  # noqa: DTZ001
        {"source": "https://user:pass@example.com"},
        {"source": "https://example.com/?api_key=abc"},
        {"source": "line\nbreak"},
        {"source": "x" * 2049},
        {"generation_context": {"api_key": "value"}},
        {"parent_skill_ids": ("nope",)},
    ):
        with pytest.raises(ValidationError):
            SkillProvenance.model_validate(values)


@pytest.mark.parametrize(
    "update",
    [
        {"skill_id": "bad"},
        {"api_version": "2.0"},
        {"kind": "agent"},
        {"revision": 0},
        {"revision": 2**31},
        {"instructions": ()},
        {"instructions": ("  ",)},
        {"instructions": ("x" * 12001,)},
        {"instructions": ("x" * 12000,) * 9},
        {"dependencies": [{"name": "a"}, {"name": "a"}]},
        {"capabilities": [{"name": "a"}, {"name": "a"}]},
        {"resources": [{"name": "a", "path": "a"}, {"name": "a", "path": "b"}]},
        {"prompts": {"password": "x"}},
        {"unknown": 1},
    ],
)
def test_skill_rejects_invalid_documents(update: dict[str, object]) -> None:
    document = make_skill().model_dump(mode="json") | update
    with pytest.raises(ValidationError):
        Skill.model_validate(document)


def test_skill_rejects_bad_lineage() -> None:
    skill = make_skill()
    parent = new_skill_id()
    for parents in ((parent, parent), (skill.skill_id,)):
        with pytest.raises(ValidationError):
            skill.replace(provenance=skill.provenance.replace(parent_skill_ids=parents))


@pytest.mark.parametrize(
    ("state", "governance"),
    [
        (SkillLifecycleState.REJECTED, {}),
        (SkillLifecycleState.REJECTED, {"rejection_event_id": EVENT, "approval_event_id": EVENT}),
        (SkillLifecycleState.ACTIVE, {"rejection_event_id": EVENT}),
        (SkillLifecycleState.PENDING_APPROVAL, {"approval_event_id": EVENT}),
        (SkillLifecycleState.PENDING_APPROVAL, {"rejection_event_id": EVENT}),
        (SkillLifecycleState.PENDING_APPROVAL, {"reviewer": "alice"}),
        (SkillLifecycleState.PENDING_APPROVAL, {"reason": "fine"}),
        (SkillLifecycleState.ACTIVE, {"approval_event_id": "not-a-uuid"}),
    ],
)
def test_lifecycle_and_governance_must_agree(
    state: SkillLifecycleState, governance: dict[str, str]
) -> None:
    with pytest.raises(ValidationError):
        make_skill(state=state, governance=SkillGovernance.model_validate(governance))


def test_valid_governance_combinations() -> None:
    approved = make_skill(governance=SkillGovernance(approval_event_id=EVENT, reviewer="alice"))
    assert approved.governance.approval_event_id == EVENT
    rejected = make_skill(
        state=SkillLifecycleState.REJECTED,
        governance=SkillGovernance(rejection_event_id=EVENT.upper(), reason="no"),
    )
    assert rejected.governance.rejection_event_id == EVENT


def test_content_digest_covers_content_but_not_lifecycle() -> None:
    skill = make_skill()
    assert skill.replace(lifecycle=SkillLifecycle(reason="x")).content_digest == (
        skill.content_digest
    )
    assert skill.replace(instructions=("Other.",)).content_digest != skill.content_digest
    assert skill.replace(revision=2).content_digest != skill.content_digest


def test_models_are_deeply_immutable() -> None:
    skill = make_skill(prompts={"system": "Be brief."})
    with pytest.raises(ValidationError):
        skill.revision = 2  # pyrefly: ignore[read-only]
    with pytest.raises(TypeError, match="immutable"):
        skill.prompts["system"] = "changed"  # pyrefly: ignore[unsupported-operation]
    with pytest.raises(ValidationError):
        skill.replace(revision=0)


def test_frozen_dict_refuses_mutation_but_copies_and_pickles() -> None:
    frozen: FrozenDict[str, int] = FrozenDict({"a": 1})
    for mutate in (
        lambda: frozen.__setitem__("b", 2),
        lambda: frozen.__delitem__("a"),
        lambda: frozen.update(b=2),
        frozen.clear,
        frozen.popitem,
        lambda: frozen.pop("a"),
        lambda: frozen.setdefault("b", 2),
        lambda: frozen.__ior__({"b": 2}),
    ):
        with pytest.raises(TypeError):
            mutate()
    assert copy.copy(frozen) is frozen
    assert copy.deepcopy(frozen) is frozen
    restored = pickle.loads(pickle.dumps(frozen))  # noqa: S301 - our own data
    assert restored == frozen
    assert isinstance(restored, FrozenDict)


def test_thaw_and_freeze() -> None:
    frozen = freeze({"a": [1, {"b": (2,)}]})
    assert frozen == {"a": (1, {"b": (2,)})}
    assert isinstance(frozen["a"][1], FrozenDict)
    assert thaw(frozen) == {"a": [1, {"b": [2]}]}
    shared = [1]
    assert thaw({"x": shared, "y": shared}) == {"x": [1], "y": [1]}
    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(ValueError, match="cycles"):
        thaw(cyclic)

    def nest(value: Any) -> Any:
        return [value]

    deep: Any = 1
    for _ in range(40):
        deep = nest(deep)
    with pytest.raises(ValueError, match="deeper"):
        thaw(deep)


@pytest.mark.parametrize(
    "key", ["api_key", "API-Key", "apiKey", "x-api-key", "access_token", "Authorization", "passwd"]
)
def test_secret_keys_are_detected(key: str) -> None:
    assert is_secret_key(key)


@pytest.mark.parametrize("key", ["tokens", "token_count", "max_tokens", "ticket", "author"])
def test_ordinary_keys_are_allowed(key: str) -> None:
    assert not is_secret_key(key)
