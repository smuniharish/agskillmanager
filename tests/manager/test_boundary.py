"""What injected collaborators return is revalidated, and their secrets are never exposed."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest
from refresh_engine import RefreshRequest

from skill_manager import (
    InMemorySkillRegistry,
    LoadSkillRequest,
    RegisterSkillRequest,
    Skill,
    SkillLifecycleState,
    SkillLookup,
    SkillManager,
    SkillManagerSetup,
    SkillQuery,
    SkillRef,
    SkillSourceError,
    SkillSourceSnapshot,
)
from skill_manager._boundary import WITHHELD, CheckedRegistry
from tests.helpers import MemorySource, RecordingSink, make_skill, memory_key

if TYPE_CHECKING:
    from collections.abc import Callable

SECRETS = (
    "postgresql://admin:hunter2@db.internal/skills",
    "https://deploy:ghp_SECRETTOKEN@git.example.com/skills.git",
    "AKIAIOSFODNN7EXAMPLE",
    "password=correct-horse",
)


def construct(**fields: Any) -> SkillSourceSnapshot:
    """Build a snapshot without validation, as a faulty custom source might."""
    return SkillSourceSnapshot.model_construct(**fields)


class LeakySource(MemorySource):
    """A custom source that puts credentials in its locators, errors and exceptions."""

    def __init__(self, source_id: str = "memory") -> None:
        super().__init__(source_id)
        for secret in SECRETS:
            self.errors[secret] = f"cannot connect to {secret}"
        self.documents[f"{SECRETS[0]}#broken"] = "a: ["


class BrokenSnapshotSource(MemorySource):
    def __init__(self, snapshot: Callable[[], Any]) -> None:
        super().__init__("broken")
        self.snapshot = snapshot

    async def load(self) -> SkillSourceSnapshot:
        return self.snapshot()


class FailingSource(MemorySource):
    async def load(self) -> SkillSourceSnapshot:
        raise SkillSourceError(f"cannot reach {SECRETS[0]}")


def leaked(text: str) -> bool:
    return any(part in text for secret in SECRETS for part in (secret, "hunter2", "ghp_", "AKIA"))


async def test_custom_source_locators_and_errors_are_never_exposed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    sink = RecordingSink()
    leaky = LeakySource()
    async with SkillManager(
        SkillManagerSetup(sources=(leaky, FailingSource("down")), observability_sink=sink)
    ) as manager:
        with pytest.raises(SkillSourceError) as caught:
            await manager.refresh(RefreshRequest())
        errors = manager.source_errors
    assert not leaked(str(caught.value))
    assert errors["down"] == "SkillSourceError"
    for secret in SECRETS:
        assert errors[memory_key(secret)] == WITHHELD
    assert "malformed" in errors[memory_key(f"{SECRETS[0]}#broken")]
    assert not any(leaked(key) or leaked(value) for key, value in errors.items())
    assert not leaked(caplog.text)
    assert not leaked(repr(sink.events))


@pytest.mark.parametrize(
    "snapshot",
    [
        lambda: {"documents": {}},
        lambda: construct(documents={1: b"x"}, errors={}),
        lambda: construct(documents={}, errors={"x": 5}),
        lambda: construct(documents="not a mapping", errors={}),
    ],
    ids=["not-a-snapshot", "bad-documents", "bad-error-value", "bad-mapping"],
)
async def test_a_malformed_snapshot_fails_only_its_source(snapshot: Callable[[], Any]) -> None:
    healthy, skill = MemorySource(), make_skill()
    healthy.put(skill)
    broken = BrokenSnapshotSource(snapshot)
    async with SkillManager(SkillManagerSetup(sources=(broken, healthy))) as manager:
        assert await manager.load(LoadSkillRequest(name_or_skill_id=skill.skill_id)) == skill
        reason = manager.source_errors["broken"]
    assert "SkillSourceSnapshot" in reason
    assert not leaked(reason)


async def test_the_last_good_revision_survives_a_malformed_snapshot() -> None:
    source, skill = MemorySource(), make_skill()
    source.put(skill)
    good = True

    class Flipping(MemorySource):
        async def load(self) -> SkillSourceSnapshot:
            if good:
                return await source.load()
            return construct(documents=None, errors={})

    async with SkillManager(SkillManagerSetup(sources=(Flipping(),))) as manager:
        assert await manager.load(LoadSkillRequest(name_or_skill_id=skill.skill_id)) == skill
        good = False
        with pytest.raises(SkillSourceError, match="memory"):
            await manager.refresh(RefreshRequest())
        assert await manager.load(LoadSkillRequest(name_or_skill_id=skill.skill_id)) == skill


async def test_a_document_that_is_not_text_is_refused() -> None:
    class BytesSource(MemorySource):
        async def read(self, ref: SkillRef) -> str | None:
            document = await super().read(ref)
            return None if document is None else document.encode()  # type: ignore[return-value]

    source, skill = BytesSource(), make_skill()
    source.put(skill)
    async with SkillManager(SkillManagerSetup(sources=(source,))) as manager:
        changed = skill.replace(revision=2, instructions=("Changed.",))
        with pytest.raises(SkillSourceError, match="not text"):
            await manager.register_skill(RegisterSkillRequest(skill=changed))
        assert await manager.load(LoadSkillRequest(name_or_skill_id=skill.skill_id)) == skill


def test_a_source_without_a_valid_source_id_is_refused() -> None:
    class Nameless(MemorySource):
        @property
        def source_id(self) -> str:
            return f"bad id {SECRETS[0]}"

    with pytest.raises(ValueError, match="valid source_id") as caught:
        SkillManagerSetup(sources=(Nameless(),))
    assert not leaked(str(caught.value))


class Lying(InMemorySkillRegistry):
    """A custom registry whose reads can be replaced by wrong answers."""

    def __init__(self) -> None:
        super().__init__()
        self.answer: Any = None
        self.closed = False

    async def get(self, ref: SkillRef) -> Skill:
        return self.answer if self.answer is not None else await super().get(ref)

    async def by_name(self, lookup: SkillLookup) -> Skill:
        return self.answer if self.answer is not None else await super().by_name(lookup)

    async def all(self, query: SkillQuery) -> tuple[Skill, ...]:
        return self.answer if self.answer is not None else await super().all(query)

    async def aclose(self) -> None:
        self.closed = True


async def test_a_custom_registry_is_checked() -> None:
    inner = Lying()
    registry = CheckedRegistry(inner)
    first, second = make_skill("first"), make_skill("second", version="2.0.0")
    for skill in (first, second):
        await registry.check_put(skill)
        await registry.put(skill)
    assert await registry.get(SkillRef(skill_id=first.skill_id)) == first
    assert await registry.by_name(SkillLookup(name="second", version="2")) == second
    assert await registry.all(SkillQuery()) == tuple(sorted((first, second), key=_id))
    wrong: list[tuple[Any, Any]] = [
        ("not a skill", registry.get(SkillRef(skill_id=first.skill_id))),
        (Skill.model_construct(), registry.get(SkillRef(skill_id=first.skill_id))),
        (second, registry.get(SkillRef(skill_id=first.skill_id))),
        (first, registry.by_name(SkillLookup(name="second"))),
        (
            make_skill("second", version="3.0"),
            registry.by_name(SkillLookup(name="second", version="2")),
        ),
        (
            make_skill("second", state=SkillLifecycleState.PENDING_APPROVAL),
            registry.by_name(SkillLookup(name="second")),
        ),
        ([first], registry.all(SkillQuery())),
        (
            (second, first) if _id(first) < _id(second) else (first, second),
            registry.all(SkillQuery()),
        ),
        ((first, first), registry.all(SkillQuery())),
        ((first,), registry.all(SkillQuery(states=frozenset({SkillLifecycleState.REJECTED})))),
    ]
    for answer, call in wrong:
        inner.answer = answer
        with pytest.raises(SkillSourceError, match="Skill registry"):
            await call
    inner.answer = None
    await registry.remove(first)
    assert await registry.all(SkillQuery()) == (second,)
    await registry.aclose()
    assert inner.closed


async def test_the_manager_wraps_custom_registries_only() -> None:
    inner = Lying()
    async with SkillManager(SkillManagerSetup(registry=inner)) as manager:
        skill = await manager.register_skill(RegisterSkillRequest(skill=make_skill()))
        inner.answer = make_skill("impostor")
        with pytest.raises(SkillSourceError, match="another Skill"):
            await manager.load(LoadSkillRequest(name_or_skill_id=skill.skill_id))
    assert not inner.closed


def _id(skill: Skill) -> str:
    return skill.skill_id
