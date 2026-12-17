"""Mandatory AGXAI evidence for every governed Skill operation."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from agxai import (
    Decision,
    DecisionType,
    Evidence,
    FailureMode,
    FinishRunRequest,
    StartRunRequest,
    XAIConfig,
    XAIPlugin,
    XAIRuntime,
)
from feedback_manager import ExecutionContext
from refresh_engine import RefreshRequest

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
    SkillManagerConfig,
    SkillManagerError,
    SkillManagerSetup,
    SkillNotFoundError,
    SkillOrigin,
    SkillQuery,
    SkillSourceError,
    dump_skill_yaml,
)
from tests.helpers import FlakyRegistry, MemorySource, StaticGenerator, make_skill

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
    runtime = XAIRuntime(XAIConfig(failure_mode=FailureMode.STRICT))
    runtime.plugins.add(plugin or Collected())
    return runtime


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
        await runtime.start_run(StartRunRequest())


async def test_an_injected_runtime_is_left_open_for_its_owner() -> None:
    runtime = strict()
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)):
        pass
    run = await runtime.start_run(StartRunRequest())
    await runtime.finish_run(FinishRunRequest(run=run))
    await runtime.close()


@pytest.mark.parametrize(
    ("failure_mode", "has_plugin", "message"),
    [
        (FailureMode.FAIL_OPEN, True, "FAIL"),
        (FailureMode.FAIL_CLOSED, False, "XAIPlugin"),
    ],
    ids=["fail-open", "no-plugin"],
)
def test_a_runtime_that_could_lose_evidence_is_refused(
    failure_mode: FailureMode, has_plugin: bool, message: str
) -> None:
    runtime = XAIRuntime(XAIConfig(failure_mode=failure_mode))
    if has_plugin:
        runtime.plugins.add(Collected())
    with pytest.raises(ValueError, match=message):
        SkillManagerSetup(xai_runtime=runtime)


async def test_operations_join_the_callers_run() -> None:
    plugin = Collected()
    runtime = strict(plugin)
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        run = await runtime.start_run(StartRunRequest())
        with runtime.activate_run(run):
            await manager.register_skill(pending())
            assert runtime.current_run is run
        await runtime.finish_run(FinishRunRequest(run=run))
    await runtime.close()
    (decision,) = [item for item in plugin.decisions() if item.selected_action == "register_skill"]
    assert decision.context.run_id == run.run_id


@pytest.mark.parametrize(("tenant", "expected_tenant"), [("acme", "acme"), (None, "configured")])
async def test_a_decision_is_correlated_with_the_agent_run(
    tenant: str | None, expected_tenant: str
) -> None:
    runtime = XAIRuntime(XAIConfig(tenant_id="configured", failure_mode=FailureMode.STRICT))
    runtime.plugins.add(Collected())
    context = ExecutionContext(tenant_id=tenant, thread_id="thread-7", run_id="run-9")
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
    assert decision.context.tenant_id == expected_tenant
    assert decision.context.metadata["agent_thread_id"] == "thread-7"
    assert decision.context.metadata["agent_run_id"] == "run-9"


async def test_a_generation_is_correlated_with_the_agent_run() -> None:
    runtime = strict()
    context = ExecutionContext(tenant_id="acme", thread_id="thread-7", run_id="run-9")
    generator = StaticGenerator(make_skill())
    with runtime.collect_runs() as runs:
        async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
            await manager.generate_skill(
                GenerateSkillRequest(generator=generator, input="x", execution_context=context)
            )
    await runtime.close()
    (decision,) = [
        item for run in runs for item in run.decisions if item.selected_action == "generate_skill"
    ]
    assert decision.context.tenant_id == "acme"
    assert decision.context.metadata["agent_run_id"] == "run-9"
    assert generator.requests[-1].execution_context == context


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
    (request,) = finish.await_args.args
    assert request.cancelled
    assert request.run.execution.status is request.status
    await runtime.close()


def register_pairs(plugin: Collected) -> tuple[list[Evidence], list[Decision]]:
    evidence = [
        item for item in plugin.evidence() if item.metadata["operation"] == "register_skill"
    ]
    decisions = [item for item in plugin.decisions() if item.selected_action == "register_skill"]
    return evidence, decisions


async def test_a_retry_in_the_callers_run_resumes_without_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = Collected()
    runtime = strict(plugin)
    decide = runtime.record_decision
    request = pending()
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.list_skills(SkillQuery())
        run = await runtime.start_run(StartRunRequest())
        with runtime.activate_run(run):
            monkeypatch.setattr(
                runtime, "record_decision", AsyncMock(side_effect=RuntimeError("offline"))
            )
            with pytest.raises(SkillEvidenceError):
                await manager.register_skill(request)
            assert await manager.list_skills(SkillQuery(states=frozenset({PENDING}))) == ()
            monkeypatch.setattr(runtime, "record_decision", decide)
            await manager.register_skill(request)
        await runtime.finish_run(FinishRunRequest(run=run))
    await runtime.close()
    (evidence,), (decision,) = register_pairs(plugin)
    assert decision.evidence_ids == (evidence.id,)
    assert decision.metadata["operation_key"] == evidence.metadata["operation_key"]


async def test_a_retry_after_cancellation_between_the_records_reuses_the_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = Collected()
    runtime = strict(plugin)
    decide = runtime.record_decision
    started = asyncio.Event()

    async def hang(*_: object, **__: object) -> None:
        started.set()
        await asyncio.Event().wait()

    request = pending()
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.list_skills(SkillQuery())
        run = await runtime.start_run(StartRunRequest())
        with runtime.activate_run(run):
            monkeypatch.setattr(runtime, "record_decision", hang)
            task = asyncio.create_task(manager.register_skill(request))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            monkeypatch.setattr(runtime, "record_decision", decide)
            await manager.register_skill(request)
        await runtime.finish_run(FinishRunRequest(run=run))
    await runtime.close()
    (evidence,), (decision,) = register_pairs(plugin)
    assert decision.evidence_ids == (evidence.id,)


async def test_attempts_in_separate_runs_share_the_operation_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = Collected()
    runtime = strict(plugin)
    request = pending()
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.list_skills(SkillQuery())
        decide = runtime.record_decision
        monkeypatch.setattr(
            runtime, "record_decision", AsyncMock(side_effect=RuntimeError("offline"))
        )
        with pytest.raises(SkillEvidenceError):
            await manager.register_skill(request)
        monkeypatch.setattr(runtime, "record_decision", decide)
        await manager.register_skill(request)
    await runtime.close()
    # Each manager-owned run is finished with its outcome, so the orphaned
    # evidence of the failed attempt is attributable through its key.
    evidence, (decision,) = register_pairs(plugin)
    assert len(evidence) == 2
    assert {item.metadata["operation_key"] for item in evidence} == {
        decision.metadata["operation_key"]
    }
    assert decision.evidence_ids == (evidence[1].id,)


def source_outcomes(plugin: Collected) -> list[dict[str, object]]:
    return [
        dict(item.metadata)
        for item in plugin.evidence()
        if item.metadata["operation"] == "load_sources" and "outcome" in item.metadata
    ]


async def test_load_evidence_matches_the_resulting_catalog() -> None:
    good, agent = make_skill("good"), make_skill("drafted", origin=SkillOrigin.AGENT)
    source = MemorySource(
        documents={
            "good.yaml": dump_skill_yaml(good),
            "z-copy.yaml": dump_skill_yaml(good),
            "broken.yaml": "metadata: [unterminated",
            "agent.yaml": dump_skill_yaml(agent),
        }
    )
    source.errors["locked.yaml"] = "PermissionError"
    offline = MemorySource("offline")
    offline.script.fail("load", OSError("postgresql://admin:super-secret@db/skills"))
    plugin = Collected()
    runtime = strict(plugin)
    setup = SkillManagerSetup(
        sources=(source, offline),
        xai_runtime=runtime,
        config=SkillManagerConfig(allow_agent_skill_creation=False),
    )
    async with SkillManager(setup) as manager:
        catalog = await manager.list_skills(SkillQuery())
        assert [skill.skill_id for skill in catalog] == [good.skill_id]
        loaded, failed = source_outcomes(plugin)
        assert failed.pop("operation_key")
        assert failed == {
            "operation": "load_sources",
            "source_id": "offline",
            "outcome": "failed",
            "failure": "OSError",
        }
        assert {key: value for key, value in loaded.items() if key.endswith("_count")} == {
            "document_count": 5,
            "accepted_count": 1,
            "retained_count": 0,
            "removed_count": 0,
            "unreadable_count": 1,
            "invalid_count": 1,
            "conflict_count": 1,
            "governance_count": 1,
            "failed_count": 0,
        }
        assert loaded["outcome"] == "partial"
        assert loaded["catalog_digest"] == sha256(good.skill_id.encode()).hexdigest()

        # A known document that turns unreadable is retained; a deleted one is removed.
        other = make_skill("other")
        source.documents = {"other.yaml": dump_skill_yaml(other)}
        source.errors = {"good.yaml": "PermissionError"}
        plugin.artifacts.clear()
        with pytest.raises(SkillSourceError, match="healthy sources were retained"):
            await manager.refresh(RefreshRequest())
        catalog = await manager.list_skills(SkillQuery())
        (reloaded, _) = source_outcomes(plugin)
        assert {skill.skill_id for skill in catalog} == {good.skill_id, other.skill_id}
        assert (
            reloaded["accepted_count"],
            reloaded["retained_count"],
            reloaded["removed_count"],
            reloaded["unreadable_count"],
        ) == (1, 1, 0, 1)

        source.errors = {}
        plugin.artifacts.clear()
        await manager.refresh(RefreshRequest())
        (reloaded, _) = source_outcomes(plugin)
        assert [skill.skill_id for skill in await manager.list_skills(SkillQuery())] == [
            other.skill_id
        ]
        assert (reloaded["outcome"], reloaded["removed_count"]) == ("loaded", 1)
    await runtime.close()
    assert not any("super-secret" in repr(item) for item in plugin.artifacts)


async def test_a_retry_after_the_change_failed_records_no_new_evidence() -> None:
    plugin = Collected()
    runtime = strict(plugin)
    registry = FlakyRegistry()
    request = pending()
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime, registry=registry)) as manager:
        await manager.list_skills(SkillQuery())
        run = await runtime.start_run(StartRunRequest())
        with runtime.activate_run(run):
            registry.script.fail("put", OSError("offline"))
            with pytest.raises(SkillManagerError):
                await manager.register_skill(request)
            await manager.register_skill(request)
        await runtime.finish_run(FinishRunRequest(run=run))
    await runtime.close()
    # The decision to register this revision was recorded once; the retry applied it.
    (evidence,), (decision,) = register_pairs(plugin)
    assert decision.evidence_ids == (evidence.id,)


async def test_a_document_the_registry_refuses_is_counted_as_failed() -> None:
    plugin = Collected()
    runtime = strict(plugin)
    registry = FlakyRegistry()
    registry.script.fail("put", OSError("offline"))
    source = MemorySource(documents={"good.yaml": dump_skill_yaml(make_skill())})
    setup = SkillManagerSetup(sources=(source,), registry=registry, xai_runtime=runtime)
    async with SkillManager(setup) as manager:
        assert await manager.list_skills(SkillQuery()) == ()
    await runtime.close()
    (outcome,) = source_outcomes(plugin)
    assert (outcome["outcome"], outcome["failed_count"], outcome["accepted_count"]) == (
        "partial",
        1,
        0,
    )


async def test_in_memory_evidence_is_bounded() -> None:
    plugin = InMemorySkillEvidence(InMemorySkillEvidenceConfig(max_artifacts=2))
    runtime = strict(plugin)
    async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
        await manager.register_skill(pending())
    await runtime.close()
    assert len(plugin.artifacts) == 2
    assert plugin.dropped > 0
    assert isinstance(plugin.artifacts[-1], Decision)
