"""Skill catalog contract and its in-memory implementation."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from packaging.version import Version

from skill_manager._types import version_key
from skill_manager.errors import SkillConflictError, SkillNotFoundError
from skill_manager.models import Skill, SkillLifecycleState

if TYPE_CHECKING:
    from collections.abc import Iterable

    from skill_manager.requests import LifecycleTransition, SkillLookup, SkillQuery, SkillRef


class SkillRegistry(ABC):
    """Validated Skill catalog used by `SkillManager`.

    Implementations may keep the catalog in process (`InMemorySkillRegistry`) or
    in a shared database (`skill_manager.postgres.PostgresSkillRegistry`). Every
    implementation must keep these promises, which
    `skill_manager.testing.SkillRegistryContract` verifies, atomically even
    when several processes share the catalog:

    - A Skill ID names one Skill: its name and version never change.
    - A revision is immutable: writing different content with the same ID and
      revision, or an older revision, raises `SkillConflictError`.
    - At most one ``ACTIVE`` revision exists per name and PEP 440 version.
    - `remove` and `replace_lifecycle` compare the stored revision with the
      one the caller decided against, and raise `SkillConflictError` when
      another writer changed it first.
    - `get` raises `SkillNotFoundError` for unknown IDs; `all` is sorted by ID.
    """

    @abstractmethod
    async def put(self, skill: Skill) -> None:
        """Insert a Skill, store a newer revision, or idempotently rewrite an identical one."""

    @abstractmethod
    async def check_put(self, skill: Skill) -> None:
        """Raise the error `put` would raise now, without writing anything."""

    @abstractmethod
    async def get(self, ref: SkillRef) -> Skill:
        """Return a Skill by immutable ID."""

    @abstractmethod
    async def by_name(self, lookup: SkillLookup) -> Skill:
        """Return the active Skill with ``lookup.name``.

        Without ``lookup.version``, return the highest PEP 440 version.
        """

    @abstractmethod
    async def all(self, query: SkillQuery) -> tuple[Skill, ...]:
        """Return every Skill matching ``query``, sorted by Skill ID."""

    @abstractmethod
    async def remove(self, skill: Skill) -> None:
        """Remove ``skill`` if it is still the stored revision.

        Raises:
            SkillNotFoundError: If the Skill is not stored.
            SkillConflictError: If the stored revision differs from ``skill``.
        """

    @abstractmethod
    async def replace_lifecycle(self, transition: LifecycleTransition) -> None:
        """Store ``transition.current`` if ``transition.previous`` is still stored.

        Raises:
            SkillNotFoundError: If the Skill is not stored.
            SkillConflictError: If the stored revision differs from
                ``transition.previous`` or activation would create a second
                active revision.
        """

    async def aclose(self) -> None:  # noqa: B027 - optional hook with a no-op default
        """Release resources; the default does nothing."""


def _check_write(existing: Skill | None, skill: Skill, active_peers: Iterable[str]) -> None:
    """Apply the write rules shared by every registry implementation.

    Args:
        existing: The stored revision with the same ID, if any.
        skill: The revision being written.
        active_peers: IDs of ``ACTIVE`` revisions with the same name and version key.

    Raises:
        SkillConflictError: If the write changes the identity, is stale,
            overwrites an immutable revision, or creates a second active revision.
    """
    if existing is not None:
        if (existing.metadata.name, existing.metadata.version) != (
            skill.metadata.name,
            skill.metadata.version,
        ):
            raise SkillConflictError(
                f"Skill {skill.skill_id!r} cannot change its name or version; use a new Skill ID"
            )
        if existing.revision > skill.revision:
            raise SkillConflictError(f"stale update for Skill {skill.skill_id!r}")
        if existing.revision == skill.revision and existing != skill:
            raise SkillConflictError(
                f"immutable Skill revision {skill.skill_id!r} cannot be overwritten"
            )
    if skill.lifecycle.state is SkillLifecycleState.ACTIVE:
        _check_single_active(skill, active_peers)


def _check_single_active(skill: Skill, active_peers: Iterable[str]) -> None:
    if any(peer != skill.skill_id for peer in active_peers):
        raise SkillConflictError(
            f"multiple active revisions for Skill {skill.metadata.name!r} "
            f"version {skill.metadata.version!r}"
        )


def _latest(skills: Iterable[Skill]) -> Skill:
    """Return the Skill with the highest PEP 440 version, breaking ties by ID."""
    return max(skills, key=lambda item: (Version(item.metadata.version), item.skill_id))


def _index_key(skill: Skill) -> tuple[str, str]:
    return skill.metadata.name, version_key(skill.metadata.version)


class InMemorySkillRegistry(SkillRegistry):
    """Concurrency-safe, process-local Skill registry.

    Stored Skills are deeply immutable, so reads share them without copying.
    """

    def __init__(self) -> None:
        self._by_id: dict[str, Skill] = {}
        self._by_key: dict[tuple[str, str], set[str]] = {}
        self._lock = asyncio.Lock()

    def _active_peers(self, skill: Skill) -> list[str]:
        return [
            skill_id
            for skill_id in self._by_key.get(_index_key(skill), ())
            if self._by_id[skill_id].lifecycle.state is SkillLifecycleState.ACTIVE
        ]

    def _stored(self, skill_id: str) -> Skill:
        try:
            return self._by_id[skill_id]
        except KeyError:
            raise SkillNotFoundError(f"Skill {skill_id!r} was not found") from None

    async def put(self, skill: Skill) -> None:
        """Insert, upgrade or idempotently rewrite one Skill."""
        async with self._lock:
            _check_write(self._by_id.get(skill.skill_id), skill, self._active_peers(skill))
            self._by_id[skill.skill_id] = skill
            self._by_key.setdefault(_index_key(skill), set()).add(skill.skill_id)

    async def check_put(self, skill: Skill) -> None:
        """Validate a write without applying it."""
        async with self._lock:
            _check_write(self._by_id.get(skill.skill_id), skill, self._active_peers(skill))

    async def get(self, ref: SkillRef) -> Skill:
        """Return a Skill by ID."""
        async with self._lock:
            return self._stored(ref.skill_id)

    async def by_name(self, lookup: SkillLookup) -> Skill:
        """Return the active Skill with a name and optional exact version."""
        async with self._lock:
            if lookup.version is None:
                ids = [
                    skill_id
                    for (name, _), members in self._by_key.items()
                    if name == lookup.name
                    for skill_id in members
                ]
            else:
                ids = list(self._by_key.get((lookup.name, version_key(lookup.version)), ()))
            matches = [
                skill
                for skill_id in ids
                if (skill := self._by_id[skill_id]).lifecycle.state is SkillLifecycleState.ACTIVE
            ]
        if not matches:
            raise SkillNotFoundError(
                f"Skill {lookup.name!r} version {lookup.version!r} was not found"
            )
        return _latest(matches)

    async def all(self, query: SkillQuery) -> tuple[Skill, ...]:
        """Return every Skill matching ``query``, sorted by ID."""
        async with self._lock:
            values = list(self._by_id.values())
        return tuple(
            sorted(
                (skill for skill in values if query.matches(skill)),
                key=lambda skill: skill.skill_id,
            )
        )

    async def remove(self, skill: Skill) -> None:
        """Remove ``skill`` if it is still the stored revision."""
        async with self._lock:
            if self._stored(skill.skill_id) != skill:
                raise SkillConflictError(f"Skill {skill.skill_id!r} changed concurrently")
            del self._by_id[skill.skill_id]
            key = _index_key(skill)
            members = self._by_key[key]
            members.discard(skill.skill_id)
            if not members:
                del self._by_key[key]

    async def replace_lifecycle(self, transition: LifecycleTransition) -> None:
        """Store the new lifecycle if the previous revision is still stored."""
        current = transition.current
        async with self._lock:
            if self._stored(current.skill_id) != transition.previous:
                raise SkillConflictError(f"Skill {current.skill_id!r} changed concurrently")
            if current.lifecycle.state is SkillLifecycleState.ACTIVE:
                _check_single_active(current, self._active_peers(current))
            self._by_id[current.skill_id] = current


__all__ = ["InMemorySkillRegistry", "SkillRegistry"]
