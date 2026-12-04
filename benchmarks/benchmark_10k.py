"""Reproducible local measurements over a synthetic catalog; no network or framework.

Each case runs warm-up rounds, then timed iterations, and reports the median and the
95th percentile (nearest rank) in milliseconds. Results are printed only: wall-clock
times depend on the machine and are not asserted anywhere.

    uv run --no-sync python benchmarks/benchmark_10k.py --size 10000 --iterations 5
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import platform
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from skill_manager import (
    DiscoverSkillsRequest,
    FilesystemSkillSource,
    FilesystemSkillSourceConfig,
    IndexSkillsRequest,
    InMemorySkillRegistry,
    ResolveDependenciesRequest,
    RetrievalLoomDiscoveryProvider,
    SaveSkillDocumentRequest,
    Skill,
    SkillDependency,
    SkillMetadata,
    SkillQuery,
    SkillRef,
    dump_skill_yaml,
    resolve_dependencies,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

CONCURRENCY = 100


def build_catalog(size: int) -> tuple[Skill, ...]:
    """Build ``size`` Skills where each one depends on two earlier Skills."""
    skills: list[Skill] = []
    for index in range(size):
        parents = sorted({index - 1, index // 2} - {index}) if index else []
        skills.append(
            Skill(
                metadata=SkillMetadata(
                    name=f"procedure-{index}",
                    version="1.0.0",
                    description=f"Catalog procedure {index} for support tasks.",
                ),
                instructions=("Apply the documented procedure.",),
                dependencies=tuple(
                    SkillDependency(name=f"procedure-{parent}", version=">=1.0")
                    for parent in parents
                ),
            )
        )
    return tuple(skills)


def percentile(samples: list[float], fraction: float) -> float:
    ordered = sorted(samples)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


async def measure(
    action: Callable[[], Awaitable[Any]], *, warmup: int, iterations: int
) -> dict[str, float | int]:
    for _ in range(warmup):
        await action()
    samples: list[float] = []
    for _ in range(iterations):
        start = time.perf_counter()
        await action()
        samples.append((time.perf_counter() - start) * 1000)
    return {
        "iterations": iterations,
        "median_ms": round(statistics.median(samples), 3),
        "p95_ms": round(percentile(samples, 0.95), 3),
    }


async def run(size: int, warmup: int, iterations: int, workdir: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}

    async def construct() -> None:
        build_catalog(size)

    results["construct_skills"] = await measure(construct, warmup=warmup, iterations=iterations)
    skills = build_catalog(size)
    refs = [SkillRef(skill_id=skill.skill_id) for skill in skills]

    async def registry_put() -> InMemorySkillRegistry:
        registry = InMemorySkillRegistry()
        for skill in skills:
            await registry.put(skill)
        return registry

    registry = await registry_put()

    async def registry_get() -> None:
        for ref in refs:
            await registry.get(ref)

    async def registry_all() -> None:
        await registry.all(SkillQuery())

    async def registry_concurrent_get() -> None:
        await asyncio.gather(*(registry.get(ref) for ref in refs[:CONCURRENCY]))

    results["registry_put_all"] = await measure(registry_put, warmup=warmup, iterations=iterations)
    results["registry_get_each"] = await measure(registry_get, warmup=warmup, iterations=iterations)
    results["registry_all"] = await measure(registry_all, warmup=warmup, iterations=iterations)
    results[f"registry_{CONCURRENCY}_concurrent_gets"] = await measure(
        registry_concurrent_get, warmup=warmup, iterations=iterations
    )

    roots = skills[-10:]

    async def resolve() -> None:
        resolve_dependencies(ResolveDependenciesRequest(roots=roots, catalog=skills))

    results["resolve_dependencies_10_roots"] = await measure(
        resolve, warmup=warmup, iterations=iterations
    )

    directory = Path(tempfile.mkdtemp(prefix="agskillmanager-bench-", dir=workdir))
    try:
        source = FilesystemSkillSource(
            FilesystemSkillSourceConfig(root=directory, source_id="bench", max_documents=size)
        )
        start = time.perf_counter()
        for skill in skills:
            await source.save(
                SaveSkillDocumentRequest(
                    skill_id=skill.skill_id, document=dump_skill_yaml(skill), expected=None
                )
            )
        elapsed = round((time.perf_counter() - start) * 1000, 3)
        results["filesystem_save_all_once"] = {
            "iterations": 1,
            "median_ms": elapsed,
            "p95_ms": elapsed,
        }

        async def load() -> None:
            snapshot = await source.load()
            if len(snapshot.documents) != size or snapshot.errors:
                raise RuntimeError("filesystem load returned an incomplete snapshot")

        results["filesystem_load_all"] = await measure(load, warmup=warmup, iterations=iterations)
    finally:
        shutil.rmtree(directory, ignore_errors=True)

    discovery = RetrievalLoomDiscoveryProvider()
    try:
        start = time.perf_counter()
        await discovery.index(IndexSkillsRequest(skills=skills))
        elapsed = round((time.perf_counter() - start) * 1000, 3)
        # Indexing is a one-time, idempotent ingestion; measuring it once avoids
        # timing the much cheaper "unchanged catalog" path on later iterations.
        results["discovery_index_once"] = {"iterations": 1, "median_ms": elapsed, "p95_ms": elapsed}
        request = DiscoverSkillsRequest(query="support tasks", top_k=10)

        async def discover() -> None:
            await discovery.discover(request)

        async def discover_concurrent() -> None:
            await asyncio.gather(*(discovery.discover(request) for _ in range(CONCURRENCY)))

        results["discovery_top10"] = await measure(discover, warmup=warmup, iterations=iterations)
        results[f"discovery_{CONCURRENCY}_concurrent_queries"] = await measure(
            discover_concurrent, warmup=warmup, iterations=iterations
        )
    finally:
        await discovery.aclose()
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=10_000, help="catalog size")
    parser.add_argument("--warmup", type=int, default=1, help="untimed rounds per case")
    parser.add_argument("--iterations", type=int, default=5, help="timed rounds per case")
    parser.add_argument(
        "--workdir",
        type=Path,
        default=Path(".benchmark_tmp"),
        help="directory for the temporary filesystem catalog (removed afterwards)",
    )
    args = parser.parse_args()
    if args.size < 10 or args.warmup < 0 or args.iterations < 1:
        parser.error("--size must be >= 10, --warmup >= 0 and --iterations >= 1")
    args.workdir.mkdir(parents=True, exist_ok=True)
    try:
        results = asyncio.run(run(args.size, args.warmup, args.iterations, args.workdir))
    finally:
        if not any(args.workdir.iterdir()):
            args.workdir.rmdir()
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "platform": sys.platform,
                "catalog_size": args.size,
                "warmup": args.warmup,
                "results": results,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
