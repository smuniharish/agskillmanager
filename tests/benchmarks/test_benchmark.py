"""Smoke tests for the benchmark script; wall-clock times are never asserted."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest

from skill_manager import (
    DiscoverSkillsRequest,
    IndexSkillsRequest,
    RetrievalLoomDiscoveryProvider,
    Skill,
    SkillMetadata,
)

BENCHMARK = Path(__file__).resolve().parents[2] / "benchmarks" / "benchmark_10k.py"
pytestmark = pytest.mark.benchmark


async def test_discovery_finds_exact_match_in_indexed_catalog() -> None:
    skills = tuple(
        Skill(
            metadata=SkillMetadata(
                name=f"procedure-{index}", version="1.0.0", description="Catalog procedure."
            ),
            instructions=("Apply the documented procedure.",),
        )
        for index in range(200)
    )
    provider = RetrievalLoomDiscoveryProvider()
    try:
        await provider.index(IndexSkillsRequest(skills=skills))
        matches = await provider.discover(DiscoverSkillsRequest(query="procedure-199", top_k=1))
    finally:
        await provider.aclose()
    assert matches == [skills[-1]]


def test_benchmark_script_reports_every_case(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "sys.argv",
        [
            "benchmark_10k.py",
            "--size",
            "20",
            "--warmup",
            "0",
            "--iterations",
            "2",
            "--workdir",
            str(tmp_path / "work"),
        ],
    )
    runpy.run_path(str(BENCHMARK), run_name="__main__")
    output = capsys.readouterr().out
    for case in (
        "construct_skills",
        "registry_put_all",
        "registry_get_each",
        "registry_all",
        "registry_100_concurrent_gets",
        "resolve_dependencies_10_roots",
        "filesystem_save_all_once",
        "filesystem_load_all",
        "discovery_index_once",
        "discovery_top10",
        "discovery_100_concurrent_queries",
    ):
        assert f'"{case}"' in output
    assert '"median_ms"' in output
    assert '"p95_ms"' in output
    assert not (tmp_path / "work").exists()
