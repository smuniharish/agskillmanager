from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from skill_manager import (
    ResolveDependenciesRequest,
    SkillConflictError,
    SkillDependency,
    SkillDependencyCycleError,
    SkillDependencyError,
    SkillLifecycleState,
    resolve_dependencies,
)
from tests.helpers import make_skill

if TYPE_CHECKING:
    from skill_manager import Skill


def dep(name: str, version: str = "*") -> SkillDependency:
    return SkillDependency(name=name, version=version)


def resolve(roots: tuple[Skill, ...], catalog: tuple[Skill, ...], **values: int) -> list[str]:
    request = ResolveDependenciesRequest(roots=roots, catalog=catalog, **values)
    return [
        f"{skill.metadata.name}@{skill.metadata.version}" for skill in resolve_dependencies(request)
    ]


def test_resolves_highest_matching_versions_dependency_first() -> None:
    base1 = make_skill("base", "1.0")
    base2 = make_skill("base", "2.0")
    util = make_skill("util", "1.0", dependencies=(dep("base", "<2"),))
    root = make_skill("root", dependencies=(dep("util"), dep("base")))
    catalog = (base2, util, base1, make_skill("base", "3.0", state=SkillLifecycleState.REJECTED))
    assert resolve((root,), catalog) == ["base@1.0", "util@1.0", "root@1.0.0"]
    assert resolve((root,), tuple(reversed(catalog))) == resolve((root,), catalog)


def test_backtracks_out_of_a_cycle() -> None:
    root = make_skill("root", dependencies=(dep("child"),))
    cyclic = make_skill("child", "2.0", dependencies=(dep("root"),))
    plain = make_skill("child", "1.0")
    assert resolve((root,), (cyclic, plain)) == ["child@1.0", "root@1.0.0"]


def test_cycles_are_reported_with_their_path() -> None:
    a = make_skill("a", dependencies=(dep("b"),))
    b = make_skill("b", dependencies=(dep("c"),))
    c = make_skill("c", dependencies=(dep("a"),))
    with pytest.raises(SkillDependencyCycleError) as caught:
        resolve((a,), (b, c))
    assert caught.value.path == ("a", "b", "c", "a")
    with pytest.raises(SkillDependencyCycleError):
        resolve((make_skill("self", dependencies=(dep("self"),)),), ())


def test_conflicts_and_missing_dependencies() -> None:
    base1 = make_skill("base", "1.0")
    left = make_skill("left", dependencies=(dep("base", "==1.0"),))
    right = make_skill("right", dependencies=(dep("base", "==2.0"),))
    with pytest.raises(SkillConflictError, match=r"conflicting .* root -> right -> base"):
        resolve(
            (make_skill("root", dependencies=(dep("left"), dep("right"))),), (base1, left, right)
        )
    with pytest.raises(SkillConflictError, match="conflicting"):
        resolve(
            (make_skill("root", dependencies=(dep("base", "==1.0"), dep("left"))),),
            (base1, make_skill("left", dependencies=(dep("base", ">1"),))),
        )
    with pytest.raises(SkillDependencyError, match="missing dependency along path root -> ghost"):
        resolve((make_skill("root", dependencies=(dep("ghost"),)),), ())


def test_duplicate_roots_and_duplicate_catalog_versions() -> None:
    with pytest.raises(SkillConflictError, match="multiple root"):
        resolve((make_skill("a"), make_skill("a", "2.0")), ())
    with pytest.raises(SkillConflictError, match="several active revisions"):
        resolve((make_skill("root"),), (make_skill("x", "1.0"), make_skill("x", "1.0.0")))


def test_versions_compare_by_pep440_equality() -> None:
    base = make_skill("base", "1.0")
    root = make_skill("root", dependencies=(dep("base", "==1.0.0"),))
    assert resolve((root,), (base,)) == ["base@1.0", "root@1.0.0"]


def test_deep_chains_do_not_recurse() -> None:
    depth = 2000
    chain = [make_skill(f"s{index}") for index in range(depth)]
    chain = [
        skill if index == depth - 1 else skill.replace(dependencies=(dep(f"s{index + 1}"),))
        for index, skill in enumerate(chain)
    ]
    limit = sys.getrecursionlimit()
    assert depth > limit / 2
    result = resolve((chain[0],), tuple(chain[1:]))
    assert result[0] == f"s{depth - 1}@1.0.0"
    assert result[-1] == "s0@1.0.0"


def test_max_steps_bounds_backtracking() -> None:
    base = make_skill("base", "1.0")
    options = tuple(
        make_skill("pick", f"{index}.0", dependencies=(dep("base", ">=2"),)) for index in range(10)
    )
    root = make_skill("root", dependencies=(dep("pick"),))
    with pytest.raises(SkillDependencyError, match="missing"):
        resolve((root,), (base, *options))
    with pytest.raises(SkillDependencyError, match="gave up after 3"):
        resolve((root,), (base, *options), max_steps=3)
