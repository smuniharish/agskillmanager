from __future__ import annotations

import asyncio

import pytest

from skill_manager import (
    InMemorySkillRegistry,
    LifecycleTransition,
    SkillConflictError,
    SkillLifecycle,
    SkillLifecycleState,
    SkillLookup,
    SkillQuery,
    SkillRef,
)
from skill_manager.registry import SkillRegistry, _latest
from skill_manager.testing import SkillRegistryContract
from tests.helpers import make_skill


class TestInMemorySkillRegistry(SkillRegistryContract):
    async def make_registry(self) -> SkillRegistry:
        return InMemorySkillRegistry()


def test_latest_breaks_version_ties_by_id() -> None:
    first, second = make_skill(version="1.0"), make_skill(version="1.0.0")
    assert _latest([first, second]) == max(first, second, key=lambda item: item.skill_id)


async def test_removing_one_of_two_revisions_keeps_the_other() -> None:
    registry = InMemorySkillRegistry()
    active = make_skill()
    pending = make_skill(state=SkillLifecycleState.PENDING_APPROVAL)
    await registry.put(active)
    await registry.put(pending)
    await registry.remove(pending)
    assert await registry.by_name(SkillLookup(name=active.metadata.name)) == active
    await registry.remove(active)
    assert await registry.all(SkillQuery()) == ()


async def test_concurrent_compare_and_swap_has_one_winner() -> None:
    registry = InMemorySkillRegistry()
    pending = make_skill(state=SkillLifecycleState.PENDING_APPROVAL)
    await registry.put(pending)
    active = pending.replace(lifecycle=SkillLifecycle())
    results = await asyncio.gather(
        registry.replace_lifecycle(LifecycleTransition(previous=pending, current=active)),
        registry.remove(pending),
        return_exceptions=True,
    )
    assert results[0] is None
    assert isinstance(results[1], SkillConflictError)
    assert await registry.get(SkillRef(skill_id=pending.skill_id)) == active
    with pytest.raises(SkillConflictError, match="changed concurrently"):
        await registry.replace_lifecycle(LifecycleTransition(previous=pending, current=active))
