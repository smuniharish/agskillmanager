"""Validation of what injected collaborators return to `SkillManager`."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING

from pydantic import ValidationError

from skill_manager._types import version_key
from skill_manager.errors import SkillSourceError
from skill_manager.models import Skill, SkillLifecycleState
from skill_manager.registry import SkillRegistry
from skill_manager.sources import SkillSourceSnapshot

if TYPE_CHECKING:
    from skill_manager.requests import LifecycleTransition, SkillLookup, SkillQuery, SkillRef

# Modules whose components are written by this package, so their output is trusted.
_PACKAGE_MODULES = frozenset(
    {"skill_manager.registry", "skill_manager.sources", "skill_manager.postgres"}
)
WITHHELD = "the reason reported by a custom source is withheld"


def is_package_component(component: object) -> bool:
    """Return whether ``component`` is an instance of a class defined by this package.

    Subclasses defined elsewhere are not: they may override any method.
    """
    return type(component).__module__ in _PACKAGE_MODULES


def checked_snapshot(snapshot: object) -> SkillSourceSnapshot:
    """Revalidate what `SkillSource.load` returned, including ``model_construct`` instances.

    Raises:
        SkillSourceError: If it is not a valid `SkillSourceSnapshot`; the
            message never includes the returned values.
    """
    if not isinstance(snapshot, SkillSourceSnapshot):
        raise SkillSourceError("the source returned no SkillSourceSnapshot")
    try:
        return SkillSourceSnapshot.model_validate(snapshot)
    except ValidationError:
        raise SkillSourceError("the source returned an invalid SkillSourceSnapshot") from None


def public_locator(locator: str) -> str:
    """Return a stable, non-reversible name for a custom source's document locator."""
    return "document-" + sha256(locator.encode()).hexdigest()[:12]


def _checked(skill: object) -> Skill:
    if not isinstance(skill, Skill):
        raise SkillSourceError("the Skill registry returned a non-Skill")
    try:
        return Skill.model_validate(skill)
    except ValidationError:
        raise SkillSourceError("the Skill registry returned an invalid Skill") from None


class CheckedRegistry(SkillRegistry):
    """Wrap a custom registry so every Skill it returns is revalidated and matches the request.

    Writes are delegated unchanged; reads raise `SkillSourceError` when the
    wrapped registry returns a malformed Skill or one that does not answer
    the request.
    """

    def __init__(self, registry: SkillRegistry) -> None:
        self._registry = registry

    async def put(self, skill: Skill) -> None:
        """Delegate."""
        await self._registry.put(skill)

    async def check_put(self, skill: Skill) -> None:
        """Delegate."""
        await self._registry.check_put(skill)

    async def get(self, ref: SkillRef) -> Skill:
        """Return the Skill, checked to have the requested ID."""
        skill = _checked(await self._registry.get(ref))
        if skill.skill_id != ref.skill_id:
            raise SkillSourceError("the Skill registry returned another Skill than requested")
        return skill

    async def by_name(self, lookup: SkillLookup) -> Skill:
        """Return the Skill, checked to be an active match of the lookup."""
        skill = _checked(await self._registry.by_name(lookup))
        if (
            skill.metadata.name != lookup.name
            or skill.lifecycle.state is not SkillLifecycleState.ACTIVE
            or (
                lookup.version is not None
                and version_key(skill.metadata.version) != version_key(lookup.version)
            )
        ):
            raise SkillSourceError("the Skill registry returned another Skill than requested")
        return skill

    async def all(self, query: SkillQuery) -> tuple[Skill, ...]:
        """Return the Skills, checked to match the query and be unique and sorted by ID."""
        skills = await self._registry.all(query)
        if not isinstance(skills, tuple):
            raise SkillSourceError("the Skill registry returned no tuple of Skills")
        checked = tuple(_checked(skill) for skill in skills)
        ids = [skill.skill_id for skill in checked]
        if ids != sorted(set(ids)) or not all(query.matches(skill) for skill in checked):
            raise SkillSourceError("the Skill registry returned Skills that do not match the query")
        return checked

    async def remove(self, skill: Skill) -> None:
        """Delegate."""
        await self._registry.remove(skill)

    async def replace_lifecycle(self, transition: LifecycleTransition) -> None:
        """Delegate."""
        await self._registry.replace_lifecycle(transition)

    async def aclose(self) -> None:
        """Delegate."""
        await self._registry.aclose()


__all__ = [
    "WITHHELD",
    "CheckedRegistry",
    "checked_snapshot",
    "is_package_component",
    "public_locator",
]
