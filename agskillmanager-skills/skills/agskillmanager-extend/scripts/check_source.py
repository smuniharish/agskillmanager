"""Run SkillSourceContract or SkillRegistryContract against a module:factory without pytest."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import sys
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from skill_manager import SkillRegistry, SkillSource, SourceLimits
from skill_manager.testing import SkillRegistryContract, SkillSourceContract

if TYPE_CHECKING:
    from collections.abc import Callable

LOOP_FACTORY = asyncio.SelectorEventLoop if sys.platform == "win32" else None


async def _build(factory: Callable[..., Any], expected: type, *arguments: Any) -> Any:
    result = factory(*arguments)
    if inspect.isawaitable(result):
        result = await result
    if not isinstance(result, expected):
        raise TypeError(f"factory must return a {expected.__name__} subclass")
    return result


def _contract(factory: Callable[..., Any], *, registry: bool) -> object:
    if registry:

        class RegistryContract(SkillRegistryContract):
            loop_factory = LOOP_FACTORY

            async def make_registry(self) -> SkillRegistry:
                return await _build(factory, SkillRegistry)

        return RegistryContract()

    class SourceContract(SkillSourceContract):
        loop_factory = LOOP_FACTORY

        async def make_source(self, limits: SourceLimits) -> SkillSource:
            return await _build(factory, SkillSource, limits)

    return SourceContract()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "factory",
        help="module:factory returning a new empty registry, or a source given its SourceLimits",
    )
    parser.add_argument("--path", type=Path, help="directory containing the factory module")
    parser.add_argument("--registry", action="store_true", help="run SkillRegistryContract instead")
    args = parser.parse_args()
    if args.path:
        sys.path.insert(0, str(args.path.resolve()))
    module, separator, name = args.factory.partition(":")
    if not separator:
        parser.error("factory must be module:factory")
    factory = getattr(importlib.import_module(module), name)
    contract = _contract(factory, registry=args.registry)
    suite = unittest.TestSuite(
        unittest.FunctionTestCase(getattr(contract, method))
        for method in sorted(dir(contract))
        if method.startswith("test_")
    )
    return int(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())


if __name__ == "__main__":
    sys.exit(main())
