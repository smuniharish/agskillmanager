from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from feedback_manager import (
    ExecutionContext,
    FeedbackIdRequest,
    FeedbackManager,
    FeedbackManagerError,
)
from mcp_capability_router import CapabilityType, MCPCapabilityRouterError
from pydantic import ValidationError

from skill_manager import (
    ApproveSkillRequest,
    BuildBundleRequest,
    CapabilityResolutionError,
    DiscoverSkillsRequest,
    GenerateSkillRequest,
    InMemorySkillRegistry,
    LoadSkillRequest,
    RegisterSkillRequest,
    RejectSkillRequest,
    ScheduleRefreshRequest,
    Skill,
    SkillApprovalError,
    SkillBundleError,
    SkillConflictError,
    SkillCreationDisabledError,
    SkillDependency,
    SkillGovernanceError,
    SkillLifecycleState,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
    SkillNotFoundError,
    SkillOrigin,
    SkillQuery,
    SkillRejectionError,
    SkillSourceError,
    dump_skill_yaml,
)
from skill_manager.errors import SkillLifecycleError
from tests.helpers import (
    MemorySource,
    RecordingSink,
    StaticGenerator,
    StaticMCPRuntime,
    capability,
    make_skill,
)


async def register(manager: SkillManager, skill: Skill) -> Skill:
    return await manager.register_skill(RegisterSkillRequest(skill=skill))


async def load(manager: SkillManager, key: str) -> Skill:
    return await manager.load(LoadSkillRequest(name_or_skill_id=key))


async def test_register_discover_bundle_remove() -> None:
    source = MemorySource()
    sink = RecordingSink()
    async with SkillManager(
        SkillManagerSetup(sources=(source,), observability_sink=sink)
    ) as manager:
        assert manager.setup.sources == (source,)
        base = await register(manager, make_skill("base"))
        root = await register(
            manager,
            make_skill(
                "root", dependencies=[SkillDependency(name="base")], prompts={"system": "hi"}
            ),
        )
        assert await load(manager, root.skill_id) == root
        assert await load(manager, "root") == root
        assert await manager.discover(DiscoverSkillsRequest(query="root")) == [root]
        bundle = await manager.build_bundle(
            BuildBundleRequest(skills=(root,), metadata={"agent": "support"})
        )
        assert bundle.dependency_order == (base.skill_id, root.skill_id)
        assert bundle.prompts == {"system": "hi"}
        assert bundle.metadata == {"agent": "support", "root_skill_ids": root.skill_id}
        assert await manager.list_skills(SkillQuery(origins=frozenset({SkillOrigin.AGENT}))) == ()
        assert len(await manager.list_skills()) == 2
        await manager.remove_skill(root.skill_id)
        with pytest.raises(SkillNotFoundError):
            await load(manager, root.skill_id)
    assert not source.closed
    assert "skill.bundle.built" in sink.names()


async def test_approval_rejection_and_regeneration() -> None:
    source = MemorySource()
    feedback = FeedbackManager()
    async with SkillManager(
        SkillManagerSetup(
            sources=(source,),
            feedback_manager=feedback,
            config=SkillManagerConfig(require_human_approval=True),
        )
    ) as manager:
        generator = StaticGenerator(make_skill())
        pending = await manager.generate_skill(
            GenerateSkillRequest(generator=generator, input="summarize")
        )
        assert pending.lifecycle.state is SkillLifecycleState.PENDING_APPROVAL
        assert source.documents == {}
        assert await manager.list_pending_skills() == (pending,)
        with pytest.raises(SkillBundleError):
            await manager.build_bundle(BuildBundleRequest(skills=(pending,)))
        rejected = await manager.reject_skill(
            RejectSkillRequest(skill_id=pending.skill_id, feedback="Add privacy rules")
        )
        with pytest.raises(SkillLifecycleError):
            await manager.remove_skill(rejected.skill_id)
        revised = await manager.generate_skill(
            GenerateSkillRequest(
                generator=generator, input="improve", parent_skill_id=rejected.skill_id
            )
        )
        assert revised.revision == 2
        assert revised.provenance.parent_skill_ids == (rejected.skill_id,)
        assert generator.requests[-1].feedback[0].payload["feedback"] == "Add privacy rules"
        context = ExecutionContext(agent_id="reviewer-agent", run_id="run-1")
        approved = await manager.approve_skill(
            ApproveSkillRequest(
                skill_id=revised.skill_id,
                reviewer="reviewer",
                reason="ok",
                metadata={"ticket": "T-1"},
                execution_context=context,
                idempotency_key="approve-1",
            )
        )
        assert approved.lifecycle.state is SkillLifecycleState.ACTIVE
        assert approved.skill_id in source.documents
        event_id = approved.governance.approval_event_id
        assert event_id is not None
        event = await feedback.get(FeedbackIdRequest(feedback_id=UUID(event_id)))
        assert event is not None
        assert event.execution_context == context
        assert event.idempotency_key == "approve-1"
        assert event.metadata["ticket"] == "T-1"
        await manager.refresh()
        assert await load(manager, approved.skill_id) == approved
        with pytest.raises(SkillLifecycleError):
            await manager.approve_skill(ApproveSkillRequest(skill_id=approved.skill_id))
    await feedback.aclose()


async def test_governance_and_secret_metadata() -> None:
    setup = SkillManagerSetup(config=SkillManagerConfig(allow_agent_skill_creation=False))
    async with SkillManager(setup) as manager:
        with pytest.raises(SkillCreationDisabledError):
            await manager.generate_skill(
                GenerateSkillRequest(generator=StaticGenerator(make_skill()), input="x")
            )
        with pytest.raises(SkillCreationDisabledError):
            await register(manager, make_skill(origin=SkillOrigin.AGENT))
    async with SkillManager() as manager:
        with pytest.raises(SkillGovernanceError):
            await register(
                manager,
                make_skill(origin=SkillOrigin.AGENT, state=SkillLifecycleState.PENDING_APPROVAL),
            )
        with pytest.raises(SkillSourceError, match="unknown"):
            await manager.register_skill(
                RegisterSkillRequest(skill=make_skill(), source_id="missing")
            )
    for metadata in (
        {"api_key": "x"},
        {"nested": {"token": "x"}},
        {"nested": [1, {"authorization": "x"}]},
    ):
        with pytest.raises(ValidationError, match="credential"):
            ApproveSkillRequest(skill_id="sk_x", metadata=metadata)
    with pytest.raises(ValidationError, match="empty"):
        RejectSkillRequest(skill_id="sk_x", feedback=" ")
    with pytest.raises(ValidationError, match="unique"):
        SkillManagerSetup(sources=(MemorySource(), MemorySource()))


async def test_sources_isolate_errors_retain_last_good_and_drop_removed() -> None:
    skill = make_skill()
    good = MemorySource("good", documents={"one": dump_skill_yaml(skill)})
    bad = MemorySource("bad")
    bad.fail_load = RuntimeError("offline")
    async with SkillManager(SkillManagerSetup(sources=(good, bad))) as manager:
        assert await load(manager, skill.skill_id) == skill
        assert "bad" in manager.source_errors
        with pytest.raises(SkillSourceError):
            await load(manager, "absent")
        good.documents["one"] = "invalid: yaml"
        with pytest.raises(SkillSourceError):
            await manager.refresh()
        assert await load(manager, skill.skill_id) == skill
        assert "good:one" in manager.source_errors
        good.documents.clear()
        bad.fail_load = None
        await manager.refresh()
        assert manager.source_errors == {}
        with pytest.raises(SkillNotFoundError):
            await load(manager, skill.skill_id)


async def test_bundle_guards() -> None:
    with pytest.raises(ValidationError, match="at least 1"):
        BuildBundleRequest(skills=())
    async with SkillManager() as manager:
        await register(manager, make_skill("first", prompts={"system": "one"}))
        await register(manager, make_skill("second", prompts={"system": "two"}))
        with pytest.raises(SkillBundleError, match="differently"):
            await manager.build_bundle(BuildBundleRequest(skills=("first", "second")))


async def test_capabilities_cache_refresh_and_errors() -> None:
    skill = make_skill(capabilities=["tickets.read"])
    request = BuildBundleRequest(skills=(skill,))
    async with SkillManager() as manager:
        await register(manager, skill)
        with pytest.raises(CapabilityResolutionError, match="no MCPRuntime"):
            await manager.build_bundle(request)
    runtime = StaticMCPRuntime([capability("tickets.read", "b"), capability("tickets.read", "a")])
    config = SkillManagerConfig(
        capability_type=CapabilityType.TOOL,
        capability_server_id="tools",
        capability_filter=lambda item: item.server_id == "tools",
        include_unhealthy_capabilities=True,
        capability_candidate_limit=7,
    )
    async with SkillManager(SkillManagerSetup(mcp_runtime=runtime, config=config)) as manager:
        await register(manager, skill)
        bundle = await manager.build_bundle(request)
        assert bundle.capabilities["tickets.read"][0].capability_id == "a"
        await manager.build_bundle(request)
        assert runtime.queries == ["tickets.read"]
        sent = runtime.requests[0]
        assert (sent.type, sent.server_id, sent.limit, sent.include_unhealthy) == (
            CapabilityType.TOOL,
            "tools",
            7,
            True,
        )
        assert sent.where is config.capability_filter
        await manager.refresh()
        runtime.capabilities = []
        with pytest.raises(CapabilityResolutionError, match="not found"):
            await manager.build_bundle(request)
        runtime.error = MCPCapabilityRouterError("offline")
        with pytest.raises(CapabilityResolutionError, match="discovery failed"):
            await manager.build_bundle(request)
    await runtime.close()


async def test_cache_eviction_and_disabled_cache() -> None:
    for size in (0, 1):
        runtime = StaticMCPRuntime([capability("one"), capability("two")])
        setup = SkillManagerSetup(
            mcp_runtime=runtime, config=SkillManagerConfig(capability_cache_size=size)
        )
        async with SkillManager(setup) as manager:
            skill = await register(manager, make_skill(capabilities=["one", "two"]))
            await manager.build_bundle(BuildBundleRequest(skills=(skill,)))
            assert len(manager._capabilities) == size
        await runtime.close()


@pytest.mark.parametrize("approve", [True, False])
@pytest.mark.parametrize("stage", ["submit", "close", "persist"])
async def test_review_failures_preserve_pending(
    approve: bool, stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = MemorySource()
    feedback = FeedbackManager()
    async with SkillManager(
        SkillManagerSetup(
            sources=(source,),
            feedback_manager=feedback,
            config=SkillManagerConfig(require_human_approval=True),
        )
    ) as manager:
        pending = await manager.generate_skill(
            GenerateSkillRequest(generator=StaticGenerator(make_skill()), input="x")
        )
        if stage == "persist":
            source.fail_save = SkillSourceError("offline")
        else:
            method = "submit" if stage == "submit" else ("resolve" if approve else "reject")
            monkeypatch.setattr(
                feedback, method, AsyncMock(side_effect=FeedbackManagerError("offline"))
            )
        operation = (
            manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))
            if approve
            else manager.reject_skill(RejectSkillRequest(skill_id=pending.skill_id, feedback="fix"))
        )
        with pytest.raises(SkillApprovalError if approve else SkillRejectionError):
            await operation
        assert (
            await load(manager, pending.skill_id)
        ).lifecycle.state is SkillLifecycleState.PENDING_APPROVAL
    await feedback.aclose()


async def test_write_and_lifecycle_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    source = MemorySource()
    registry = InMemorySkillRegistry()
    async with SkillManager(SkillManagerSetup(sources=(source,), registry=registry)) as manager:
        with monkeypatch.context() as patch:
            patch.setattr(registry, "put", AsyncMock(side_effect=SkillConflictError("race")))
            with pytest.raises(SkillConflictError):
                await register(manager, make_skill())
            assert source.documents == {}
        skill = await register(manager, make_skill())
        with pytest.raises(SkillConflictError, match="changed"):
            await manager._replace_lifecycle(skill, previous=make_skill())
        monkeypatch.setattr(
            registry, "replace_lifecycle", AsyncMock(side_effect=SkillConflictError("race"))
        )
        with pytest.raises(SkillConflictError):
            await manager._replace_lifecycle(skill, previous=skill)
        assert source.documents[skill.skill_id] == dump_skill_yaml(skill)


async def test_scheduler_and_observability_errors() -> None:
    async with SkillManager(
        SkillManagerSetup(observability_sink=RecordingSink(fail=True))
    ) as manager:
        await register(manager, make_skill())
        assert len(manager.observability_errors) == 1
        await manager.schedule_refresh(
            ScheduleRefreshRequest(interval=3600, run_immediately=True, metadata={"job": "nightly"})
        )
        await asyncio.sleep(0.05)
        with pytest.raises(SkillGovernanceError, match="already"):
            await manager.schedule_refresh(ScheduleRefreshRequest(interval=3600))
    assert manager._scheduler is None
