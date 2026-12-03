"""Deterministic, bounded dependency resolution."""

from __future__ import annotations

import heapq
from functools import cache
from typing import TYPE_CHECKING, NamedTuple

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from skill_manager._types import version_key
from skill_manager.errors import (
    SkillConflictError,
    SkillDependencyCycleError,
    SkillDependencyError,
)
from skill_manager.models import Skill, SkillDependency, SkillLifecycleState

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from skill_manager.requests import ResolveDependenciesRequest


class _Requirement(NamedTuple):
    parent: Skill
    dependency: SkillDependency
    path: tuple[str, ...]


class _Node(NamedTuple):
    """One cell of the immutable stack of unresolved requirements."""

    requirement: _Requirement
    rest: _Node | None


type _Pending = _Node | None
"""Requirements still to satisfy, as an immutable linked list shared between choices."""


class _Choice:
    __slots__ = ("edges", "index", "options", "requirement", "rest")

    def __init__(
        self, requirement: _Requirement, rest: _Pending, options: Sequence[_Candidate], edges: int
    ) -> None:
        self.requirement = requirement
        self.rest = rest
        self.options = options
        self.index = 0
        self.edges = edges


class _Candidate(NamedTuple):
    version: Version
    skill: Skill


@cache
def _specifier(version: str) -> SpecifierSet | None:
    return None if version == "*" else SpecifierSet(version)


def _satisfies(candidate: _Candidate, dependency: SkillDependency) -> bool:
    spec = _specifier(dependency.version)
    return spec is None or candidate.version in spec


def _index(catalog: Iterable[Skill]) -> dict[str, list[_Candidate]]:
    by_name: dict[str, list[_Candidate]] = {}
    seen: dict[tuple[str, str], str] = {}
    for skill in catalog:
        if skill.lifecycle.state is not SkillLifecycleState.ACTIVE:
            continue
        key = (skill.metadata.name, version_key(skill.metadata.version))
        if seen.setdefault(key, skill.skill_id) != skill.skill_id:
            raise SkillConflictError(
                f"the catalog holds several active revisions of Skill {key[0]!r} "
                f"version {skill.metadata.version!r}"
            )
        by_name.setdefault(skill.metadata.name, []).append(
            _Candidate(Version(skill.metadata.version), skill)
        )
    for candidates in by_name.values():
        candidates.sort(key=lambda item: item.version, reverse=True)
    return by_name


def resolve_dependencies(request: ResolveDependenciesRequest) -> tuple[Skill, ...]:
    """Resolve the transitive dependencies of the roots against the active catalog.

    The search prefers the highest matching version of each dependency and
    backtracks when a later constraint or a cycle rules it out. One revision
    is chosen per Skill name, shared by every Skill that depends on it.

    Returns:
        The roots and their dependencies in dependency-first order, ties broken
        by name, version and Skill ID, so equal inputs always produce equal output.

    Raises:
        SkillDependencyError: If a dependency has no matching active revision,
            or no solution is found within ``request.max_steps`` selections.
        SkillDependencyCycleError: If every candidate selection forms a cycle.
        SkillConflictError: If two roots share a name, constraints conflict,
            or the catalog holds two active revisions of one version.
    """
    return _resolve(request.roots, request.catalog, request.max_steps)


def _resolve(roots: Sequence[Skill], catalog: Iterable[Skill], max_steps: int) -> tuple[Skill, ...]:
    by_name = _index(catalog)
    chosen: dict[str, _Candidate] = {}
    for root in sorted(roots, key=lambda item: (item.metadata.name, item.skill_id)):
        if root.metadata.name in chosen:
            raise SkillConflictError(
                f"multiple root revisions selected for Skill {root.metadata.name!r}"
            )
        chosen[root.metadata.name] = _Candidate(Version(root.metadata.version), root)
    pending: _Pending = None
    for candidate in reversed(list(chosen.values())):
        pending = _push_children(candidate.skill, (candidate.skill.metadata.name,), pending)

    edges: list[tuple[str, str]] = []
    stack: list[_Choice] = []
    first_failure: SkillDependencyError | SkillConflictError | None = None
    steps = 0

    def choose(choice: _Choice) -> _Pending:
        nonlocal steps
        steps += 1
        if steps > max_steps:
            raise SkillDependencyError(
                f"dependency resolution gave up after {max_steps} candidate selections"
            )
        requirement, candidate = choice.requirement, choice.options[choice.index]
        chosen[requirement.dependency.name] = candidate
        edges.append((requirement.parent.skill_id, candidate.skill.skill_id))
        return _push_children(
            candidate.skill, (*requirement.path, requirement.dependency.name), choice.rest
        )

    while True:
        failure: SkillDependencyError | SkillConflictError | None = None
        while pending is not None and failure is None:
            requirement, rest = pending
            dependency = requirement.dependency
            path = " -> ".join((*requirement.path, dependency.name))
            selected = chosen.get(dependency.name)
            if selected is not None:
                if not _satisfies(selected, dependency):
                    failure = SkillConflictError(
                        f"conflicting dependency constraints along path {path}"
                    )
                else:
                    edges.append((requirement.parent.skill_id, selected.skill.skill_id))
                    pending = rest
                continue
            options = [
                candidate
                for candidate in by_name.get(dependency.name, ())
                if _satisfies(candidate, dependency)
            ]
            if not options:
                failure = SkillDependencyError(
                    f"missing dependency along path {path} (requires {dependency.version})"
                )
                continue
            choice = _Choice(requirement, rest, options, len(edges))
            stack.append(choice)
            pending = choose(choice)
        if failure is None:
            try:
                return _order([candidate.skill for candidate in chosen.values()], edges)
            except SkillDependencyCycleError as error:
                failure = error
        first_failure = first_failure or failure
        while stack:
            choice = stack[-1]
            del chosen[choice.requirement.dependency.name]
            del edges[choice.edges :]
            choice.index += 1
            if choice.index < len(choice.options):
                pending = choose(choice)
                break
            stack.pop()
        else:
            raise first_failure


def _push_children(skill: Skill, path: tuple[str, ...], pending: _Pending) -> _Pending:
    for dependency in sorted(skill.dependencies, key=lambda item: item.name, reverse=True):
        pending = _Node(_Requirement(skill, dependency, path), pending)
    return pending


def _order(skills: Sequence[Skill], edges: Iterable[tuple[str, str]]) -> tuple[Skill, ...]:
    """Return ``skills`` dependency-first using Kahn's algorithm with a deterministic heap."""
    by_id = {skill.skill_id: skill for skill in skills}
    children: dict[str, set[str]] = {skill_id: set() for skill_id in by_id}
    parents: dict[str, set[str]] = {skill_id: set() for skill_id in by_id}
    for parent, child in edges:
        children[parent].add(child)
        parents[child].add(parent)

    def key(skill_id: str) -> tuple[str, Version, str]:
        skill = by_id[skill_id]
        return skill.metadata.name, Version(skill.metadata.version), skill_id

    remaining = {skill_id: len(items) for skill_id, items in children.items()}
    ready = [key(skill_id) for skill_id, count in remaining.items() if count == 0]
    heapq.heapify(ready)
    result: list[Skill] = []
    while ready:
        skill_id = heapq.heappop(ready)[2]
        result.append(by_id[skill_id])
        del remaining[skill_id]
        for parent in parents[skill_id]:
            remaining[parent] -= 1
            if remaining[parent] == 0:
                heapq.heappush(ready, key(parent))
    if remaining:
        raise SkillDependencyCycleError(_cycle(remaining, children, by_id, key))
    return tuple(result)


def _cycle(
    remaining: dict[str, int],
    children: dict[str, set[str]],
    by_id: dict[str, Skill],
    key: Callable[[str], tuple[str, Version, str]],
) -> tuple[str, ...]:
    """Follow unresolved dependencies from the smallest remaining Skill until one repeats."""
    current = min(remaining, key=key)
    walk: list[str] = []
    while current not in walk:
        walk.append(current)
        current = min((child for child in children[current] if child in remaining), key=key)
    cycle = [*walk[walk.index(current) :], current]
    return tuple(by_id[skill_id].metadata.name for skill_id in cycle)


__all__ = ["resolve_dependencies"]
