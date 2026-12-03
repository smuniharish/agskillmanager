from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from agxai import DecisionInput, EvidenceInput, EvidenceType, XAIRuntime

from skill_manager import BuildBundleRequest, GenerateSkillRequest, SkillManager, SkillManagerSetup
from skill_manager._xai import record_decision
from tests.helpers import StaticGenerator, make_skill


def generate() -> GenerateSkillRequest:
    return GenerateSkillRequest(generator=StaticGenerator(make_skill()), input="summarize")


async def test_decisions_join_current_run_or_create_their_own() -> None:
    runtime = XAIRuntime()
    with runtime.collect_runs() as runs:
        async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
            skill = await manager.generate_skill(generate())
            bundle = BuildBundleRequest(skills=(skill,))
            await manager.build_bundle(bundle)
            run = await runtime.start_run({"test": True})
            with runtime.activate_run(run):
                await manager.build_bundle(bundle)
            await runtime.finish_run(run)
            assert manager.observability_errors == ()
    assert len(runs) == 3
    decisions = [decision for run in runs for decision in run.decisions]
    assert {decision.selected_action for decision in decisions} == {
        "generate_skill",
        "build_bundle",
    }
    assert all(len(decision.evidence_ids) == 1 for decision in decisions)
    await runtime.close()


async def test_recording_failure_finishes_owned_run(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = XAIRuntime()
    monkeypatch.setattr(runtime, "record_evidence", AsyncMock(side_effect=RuntimeError("offline")))
    with pytest.raises(RuntimeError, match="offline"):
        await record_decision(
            runtime,
            EvidenceInput(evidence_type=EvidenceType.RULE, summary="test"),
            DecisionInput(selected_action="test"),
        )
    assert runtime.current_run is None
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.generate_skill(generate())
        assert len(manager.observability_errors) == 1
    await runtime.close()
