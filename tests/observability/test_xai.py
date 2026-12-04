"""Mandatory AGXAI evidence for every governed Skill operation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from agxai import (
    Decision,
    DecisionType,
    Evidence,
    FailureMode,
    XAIConfig,
    XAIPlugin,
    XAIRuntime,
)
from feedback_manager import ExecutionContext

from skill_manager import (
    ApproveSkillRequest,
    BuildBundleRequest,
    DiscoverSkillsRequest,
    GenerateSkillRequest,
    InMemorySkillEvidence,
    InMemorySkillEvidenceConfig,
    RegisterSkillRequest,
    RejectSkillRequest,
    RemoveSkillRequest,
    SkillEvidenceError,
    SkillLifecycleState,
    SkillManager,
    SkillManagerSetup,
    SkillNotFoundError,
    SkillOrigin,
    SkillQuery,
)
from tests.helpers import StaticGenerator, make_skill

if TYPE_CHECKING:
    from agxai import SemanticArtifact

PENDING = SkillLifecycleState.PENDING_APPROVAL
SECRET_INSTRUCTION = "Use the token sk-live-hunter2 for every call."


class Collected(XAIPlugin):
    """Keeps every artifact, like a durable store would persist them."""

    def __init__(self) -> None:
        self.artifacts: list[SemanticArtifact] = []

    async def record(self, artifact: SemanticArtifact) -> None:
        self.artifacts.append(artifact)

    def decisions(self) -> list[Decision]:
        return [item for item in self.artifacts if isinstance(item, Decision)]

    def evidence(self) -> list[Evidence]:
        return [item for item in self.artifacts if isinstance(item, Evidence)]


def strict(plugin: XAIPlugin | None = None) -> XAIRuntime:
    return XAIRuntime(XAIConfig(failure_mode=FailureMode.STRICT), plugins=(plugin or Collected(),))


def pending(name: str = "summarize-ticket") -> RegisterSkillRequest:
    return RegisterSkillRequest(
        skill=make_skill(
            name, origin=SkillOrigin.AGENT, state=PENDING, instructions=(SECRET_INSTRUCTION,)
        )
    )


async def test_every_governed_operation_records_linked_evidence() -> None:
    plugin = Collected()
    runtime = strict(plugin)
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        assert manager.xai_runtime is runtime
        approved = await manager.register_skill(pending("approved"))
        await manager.approve_skill(ApproveSkillRequest(skill_id=approved.skill_id, reviewer="ana"))
        refused = await manager.register_skill(pending("refused"))
        await manager.reject_skill(
            RejectSkillRequest(skill_id=refused.skill_id, feedback="No.", reviewer="ana")
        )
        generated = await manager.generate_skill(
            GenerateSkillRequest(generator=StaticGenerator(make_skill("drafted")), input="draft")
        )
        await manager.discover(DiscoverSkillsRequest(query="approved"))
        await manager.build_bundle(BuildBundleRequest(skills=(generated,)))
        await manager.remove_skill(RemoveSkillRequest(skill_id=approved.skill_id))
    await runtime.close()
    actions = [decision.selected_action for decision in plugin.decisions()]
    assert set(actions) == {
        "load_sources",
        "register_skill",
        "approve_skill",
        "reject_skill",
        "generate_skill",
        "discover_skills",
        "build_bundle",
        "remove_skill",
    }
    by_action = {decision.selected_action: decision for decision in plugin.decisions()}
    assert by_action["approve_skill"].decision_type is DecisionType.APPROVAL
    assert by_action["reject_skill"].decision_type is DecisionType.REJECTION
    assert by_action["approve_skill"].metadata["skill_id"] == approved.skill_id
    assert by_action["approve_skill"].metadata["skill_revision"] == approved.revision
    assert by_action["approve_skill"].metadata["content_digest"] == approved.content_digest
    evidence_ids = {item.id for item in plugin.evidence()}
    assert all(set(decision.evidence_ids) <= evidence_ids for decision in plugin.decisions())
    assert all(decision.evidence_ids for decision in plugin.decisions())
    # Evidence identifies a Skill revision; it never copies the Skill content.
    assert not any(SECRET_INSTRUCTION in repr(item) for item in plugin.artifacts)


async def test_the_default_runtime_keeps_evidence_in_memory_and_is_closed() -> None:
    manager = SkillManager()
    runtime = manager.xai_runtime
    assert runtime.config.failure_mode is FailureMode.STRICT
    (plugin,) = runtime.plugins.plugins
    assert isinstance(plugin, InMemorySkillEvidence)
    async with manager:
        await manager.register_skill(pending())
    assert any(isinstance(item, Decision) for item in plugin.artifacts)
    with pytest.raises(Exception, match="closed"):
        await runtime.start_run({})


async def test_an_injected_runtime_is_left_open_for_its_owner() -> None:
    runtime = strict()
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)):
        pass
    run = await runtime.start_run({})
    await runtime.finish_run(run)
    await runtime.close()


@pytest.mark.parametrize(
    ("runtime", "message"),
    [
        (XAIRuntime(XAIConfig(failure_mode=FailureMode.FAIL_OPEN), plugins=(Collected(),)), "FAIL"),
        (XAIRuntime(XAIConfig(failure_mode=FailureMode.FAIL_CLOSED)), "XAIPlugin"),
    ],
    ids=["fail-open", "no-plugin"],
)
def test_a_runtime_that_could_lose_evidence_is_refused(runtime: XAIRuntime, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        SkillManagerSetup(xai_runtime=runtime)


async def test_operations_join_the_callers_run() -> None:
    plugin = Collected()
    runtime = strict(plugin)
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        run = await runtime.start_run({})
        with runtime.activate_run(run):
            await manager.register_skill(pending())
            assert runtime.current_run is run
        await runtime.finish_run(run)
    await runtime.close()
    (decision,) = [item for item in plugin.decisions() if item.selected_action == "register_skill"]
    assert decision.context.run_id == run.run_id


async def test_a_decision_is_correlated_with_the_agent_run() -> None:
    runtime = strict()
    context = ExecutionContext(tenant_id="acme", thread_id="thread-7", run_id="run-9")
    with runtime.collect_runs() as runs:
        async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
            skill = await manager.register_skill(pending())
            await manager.approve_skill(
                ApproveSkillRequest(
                    skill_id=skill.skill_id, reviewer="ana", execution_context=context
                )
            )
    await runtime.close()
    (decision,) = [
        item for run in runs for item in run.decisions if item.selected_action == "approve_skill"
    ]
    assert decision.context.tenant_id == "acme"
    assert decision.context.metadata["agent_thread_id"] == "thread-7"
    assert decision.context.metadata["agent_run_id"] == "run-9"


async def test_a_change_without_evidence_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = strict()
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.list_skills(SkillQuery())
        monkeypatch.setattr(
            runtime, "record_evidence", AsyncMock(side_effect=RuntimeError("disk full"))
        )
        with pytest.raises(SkillEvidenceError, match="register_skill") as caught:
            await manager.register_skill(pending())
        assert "disk full" not in str(caught.value)
        assert runtime.current_run is None
        assert await manager.list_skills(SkillQuery(states=frozenset({PENDING}))) == ()
        monkeypatch.undo()
        # A retry once evidence can be recorded again succeeds.
        await manager.register_skill(pending())
    await runtime.close()


async def test_an_unstartable_run_refuses_the_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = strict()
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.list_skills(SkillQuery())
        monkeypatch.setattr(runtime, "start_run", AsyncMock(side_effect=RuntimeError("offline")))
        with pytest.raises(SkillEvidenceError, match="could not start"):
            await manager.register_skill(pending())
        monkeypatch.undo()
        assert await manager.list_skills(SkillQuery(states=frozenset({PENDING}))) == ()
    await runtime.close()


async def test_an_unfinished_run_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = strict()
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.list_skills(SkillQuery())
        monkeypatch.setattr(runtime, "finish_run", AsyncMock(side_effect=RuntimeError("offline")))
        with pytest.raises(SkillEvidenceError, match="was applied") as applied:
            await manager.register_skill(pending())
        assert "offline" not in str(applied.value)
        # The failure of the operation itself is kept; the finishing failure is noted.
        with pytest.raises(SkillNotFoundError) as missing:
            await manager.remove_skill(RemoveSkillRequest(skill_id=make_skill().skill_id))
        assert any("could not be finished" in note for note in missing.value.__notes__)
        monkeypatch.undo()
    await runtime.close()


async def test_a_cancelled_operation_finishes_a_cancelled_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = strict()
    started = asyncio.Event()

    async def hang(*_: object, **__: object) -> None:
        started.set()
        await asyncio.Event().wait()

    finish = AsyncMock(wraps=runtime.finish_run)
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.list_skills(SkillQuery())
        monkeypatch.setattr(runtime, "record_evidence", hang)
        monkeypatch.setattr(runtime, "finish_run", finish)
        task = asyncio.create_task(manager.register_skill(pending()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        monkeypatch.undo()
    assert finish.await_args is not None
    assert finish.await_args.kwargs == {"cancelled": True}
    await runtime.close()


async def test_in_memory_evidence_is_bounded() -> None:
    plugin = InMemorySkillEvidence(InMemorySkillEvidenceConfig(max_artifacts=2))
    runtime = strict(plugin)
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.register_skill(pending())
    await runtime.close()
    assert len(plugin.artifacts) == 2
    assert plugin.dropped > 0
    assert isinstance(plugin.artifacts[-1], Decision)
