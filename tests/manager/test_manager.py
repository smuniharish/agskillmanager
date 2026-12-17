from __future__ import annotations

import asyncio
import traceback
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from mcp_capability_router import Capability, MCPCapabilityRouterError, RetrieveRequest
from pydantic import ValidationError
from refresh_engine import (
    RefreshEngine,
    RefreshError,
    RefreshIssue,
    RefreshPhase,
    RefreshRequest,
    RefreshResult,
    RefreshStatus,
    SchedulerState,
    TriggerSource,
)

from skill_manager import (
    ApproveSkillRequest,
    BuildBundleRequest,
    CapabilityResolutionError,
    DiscoverSkillsRequest,
    DiscoveryProvider,
    GenerateSkillRequest,
    LoadSkillRequest,
    RegisterSkillRequest,
    RejectSkillRequest,
    RemoveSkillRequest,
    ScheduleRefreshRequest,
    Skill,
    SkillBundleError,
    SkillCapability,
    SkillConflictError,
    SkillCreationDisabledError,
    SkillDependency,
    SkillDiscoveryError,
    SkillDiscoveryFilters,
    SkillGenerationError,
    SkillGovernanceError,
    SkillLifecycleError,
    SkillLifecycleState,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
    SkillMetadata,
    SkillNotFoundError,
    SkillObservabilityEvent,
    SkillOrigin,
    SkillQuery,
    SkillReference,
    SkillSourceError,
    SkillSourceSnapshot,
    SkillValidationError,
    SkillValidator,
)
from skill_manager._boundary import WITHHELD
from tests.helpers import (
    FlakyRegistry,
    MemorySource,
    RecordingSink,
    StaticGenerator,
    StaticMCPRuntime,
    capability,
    make_skill,
    memory_key,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from skill_manager.requests import IndexSkillsRequest

PENDING = frozenset({SkillLifecycleState.PENDING_APPROVAL})


@pytest.fixture
async def source() -> MemorySource:
    return MemorySource()


@pytest.fixture
async def sink() -> RecordingSink:
    return RecordingSink()


@pytest.fixture
async def manager(source: MemorySource, sink: RecordingSink) -> AsyncIterator[SkillManager]:
    async with SkillManager(
        SkillManagerSetup(sources=(source,), observability_sink=sink)
    ) as manager:
        yield manager


def load(name_or_skill_id: str, version: str | None = None) -> LoadSkillRequest:
    return LoadSkillRequest(name_or_skill_id=name_or_skill_id, version=version)


def register(skill: Skill, source_id: str | None = None) -> RegisterSkillRequest:
    return RegisterSkillRequest(skill=skill, source_id=source_id)


async def refresh(manager: SkillManager) -> None:
    await manager.refresh(RefreshRequest())


class FakeRefreshEngine(RefreshEngine):
    def __init__(self, outcome: RefreshStatus | Exception) -> None:
        self.outcome = outcome
        self.requests: list[RefreshRequest] = []

    async def refresh(self, request: RefreshRequest, /) -> RefreshResult:
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        now = datetime.now(UTC)
        errors = (
            (RefreshIssue(phase=RefreshPhase.EXECUTION, message="test refresh failed"),)
            if self.outcome in (RefreshStatus.PARTIAL, RefreshStatus.FAILED)
            else ()
        )
        return RefreshResult(
            refresh_id="refresh",
            request=request,
            status=self.outcome,
            started_at=now,
            completed_at=now,
            duration=0.0,
            errors=errors,
        )


class ListProvider(DiscoveryProvider):
    """Return a fixed result list, whatever the query, and count index calls."""

    def __init__(self, results: list[Any] | None = None) -> None:
        self.results = results or []
        self.indexed: list[tuple[Skill, ...]] = []
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()

    async def index(self, request: IndexSkillsRequest) -> None:
        self.started.set()
        if self.gate is not None:
            gate, self.gate = self.gate, None
            await gate.wait()
        self.indexed.append(request.skills)

    async def discover(self, request: DiscoverSkillsRequest) -> list[Skill]:
        return self.results


async def test_defaults_and_registry_only_operation() -> None:
    async with SkillManager() as manager:
        assert manager.setup.sources == ()
        assert manager.config == SkillManagerConfig()
        skill = await manager.register_skill(register(make_skill(version="1.0")))
        assert await manager.load(load(skill.skill_id)) == skill
        assert await manager.load(load("summarize-ticket")) == skill
        assert await manager.load(load("summarize-ticket", "1.0.0")) == skill
        assert await manager.list_skills(SkillQuery()) == (skill,)
        await manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
        with pytest.raises(SkillNotFoundError):
            await manager.load(load(skill.skill_id))
        assert dict(manager.source_errors) == {}
        assert manager.observability_errors == ()


async def test_register_persists_and_emits(
    manager: SkillManager, source: MemorySource, sink: RecordingSink
) -> None:
    skill = await manager.register_skill(register(make_skill()))
    assert list(source.documents) == [skill.skill_id]
    assert sink.events[-1].name == "skill.registered"
    assert sink.events[-1].attributes["persisted"] is True
    newer = skill.replace(revision=2, instructions=("Revised.",))
    assert await manager.register_skill(register(newer, "memory")) == newer
    assert list(source.documents) == [skill.skill_id]


async def test_register_targets_and_policy() -> None:
    with pytest.raises(ValidationError, match="unique"):
        SkillManagerSetup(sources=(MemorySource("same"), MemorySource("same")))
    first, second = MemorySource("first"), MemorySource("second")
    config = SkillManagerConfig(allow_agent_skill_creation=False)
    async with SkillManager(SkillManagerSetup(sources=(first, second), config=config)) as manager:
        skill = await manager.register_skill(register(make_skill(), "second"))
        assert list(second.documents) == [skill.skill_id]
        with pytest.raises(SkillConflictError, match="belongs to source 'second'"):
            await manager.register_skill(register(skill, "first"))
        with pytest.raises(SkillSourceError, match="unknown Skill source"):
            await manager.register_skill(register(make_skill("other"), "third"))
        with pytest.raises(SkillLifecycleError, match="only by reject_skill"):
            await manager.register_skill(
                register(make_skill("other", state=SkillLifecycleState.REJECTED))
            )
        with pytest.raises(SkillCreationDisabledError):
            await manager.register_skill(register(make_skill("other", origin=SkillOrigin.AGENT)))
        with pytest.raises(SkillCreationDisabledError):
            await manager.generate_skill(
                GenerateSkillRequest(generator=StaticGenerator(make_skill()), input="x")
            )


class SlowSource(MemorySource):
    def __init__(self) -> None:
        super().__init__()
        self.loads = 0

    async def load(self) -> SkillSourceSnapshot:
        self.loads += 1
        await asyncio.sleep(0)
        return await super().load()


async def test_concurrent_first_use_loads_sources_once() -> None:
    source = SlowSource()
    source.put(make_skill())
    async with SkillManager(SkillManagerSetup(sources=(source,))) as manager:
        first, second = await asyncio.gather(
            manager.list_skills(SkillQuery()), manager.list_skills(SkillQuery())
        )
        assert first == second
        assert len(first) == 1
        assert source.loads == 1


async def test_load_reports_unreadable_sources(source: MemorySource) -> None:
    source.script.always["load"] = RuntimeError("offline")
    async with SkillManager(SkillManagerSetup(sources=(source,))) as manager:
        with pytest.raises(SkillSourceError, match="source_errors"):
            await manager.load(load("summarize-ticket"))
        assert manager.source_errors == {"memory": "RuntimeError"}


async def test_discover_filters_and_bounds(manager: SkillManager, sink: RecordingSink) -> None:
    ticket = await manager.register_skill(register(make_skill(tags=("ops",))))
    invoice = await manager.register_skill(
        register(make_skill("invoice-review", instructions=("Review the invoice.",)))
    )
    found = await manager.discover(DiscoverSkillsRequest(query="invoice"))
    assert found[0] == invoice
    everything = await manager.discover(DiscoverSkillsRequest(query="", top_k=1))
    assert everything == [min(ticket, invoice, key=lambda skill: skill.skill_id)]
    filtered = DiscoverSkillsRequest(query="", filters=SkillDiscoveryFilters(tag="ops"))
    assert await manager.discover(filtered) == [ticket]
    assert sink.events[-1].attributes["filtered"] is True


async def test_custom_provider_results_are_validated_by_the_manager() -> None:
    provider = ListProvider()
    async with SkillManager(SkillManagerSetup(discovery=provider)) as manager:
        active = await manager.register_skill(register(make_skill("active-one")))
        second = await manager.register_skill(register(make_skill("active-two")))
        third = await manager.register_skill(register(make_skill("active-three")))
        pending = await manager.register_skill(
            register(make_skill("pending", state=SkillLifecycleState.PENDING_APPROVAL))
        )
        provider.results = [make_skill("unknown"), pending, active, active, second, third]
        assert await manager.discover(DiscoverSkillsRequest(query="x", top_k=2)) == [
            active,
            second,
        ]
        stale = active.replace(instructions=("Stale copy.",))
        provider.results = [stale]
        assert await manager.discover(DiscoverSkillsRequest(query="x")) == [active]
        assert provider.indexed[-1] == tuple(
            sorted((active, second, third), key=lambda s: s.skill_id)
        )
        provider.results = ["not a skill"]
        with pytest.raises(SkillDiscoveryError, match="non-Skill"):
            await manager.discover(DiscoverSkillsRequest(query="x"))


async def test_index_is_rebuilt_when_the_catalog_changes_during_indexing() -> None:
    provider = ListProvider()
    async with SkillManager(SkillManagerSetup(discovery=provider)) as manager:
        provider.gate = gate = asyncio.Event()
        discovery = asyncio.create_task(manager.discover(DiscoverSkillsRequest(query="x")))
        await provider.started.wait()
        skill = await manager.register_skill(register(make_skill()))
        gate.set()
        await discovery
        assert provider.indexed == [(), (skill,)]


async def test_generate_and_revise(sink: RecordingSink) -> None:
    config = SkillManagerConfig(require_human_approval=True)
    async with SkillManager(SkillManagerSetup(config=config, observability_sink=sink)) as manager:
        generator = StaticGenerator(make_skill(state=SkillLifecycleState.ACTIVE))
        draft = await manager.generate_skill(GenerateSkillRequest(generator=generator, input="x"))
        assert draft.lifecycle.state is SkillLifecycleState.PENDING_APPROVAL
        assert draft.provenance.origin is SkillOrigin.AGENT
        assert draft.provenance.source == "StaticGenerator"
        with pytest.raises(SkillLifecycleError, match="only a REJECTED"):
            await manager.generate_skill(
                GenerateSkillRequest(generator=generator, input="x", parent_skill_id=draft.skill_id)
            )
        rejected = await manager.reject_skill(
            RejectSkillRequest(skill_id=draft.skill_id, feedback="Too vague.", metadata={"n": 1})
        )
        revised = await manager.generate_skill(
            GenerateSkillRequest(generator=generator, input="y", parent_skill_id=draft.skill_id)
        )
        assert revised.revision == rejected.revision + 1
        assert revised.provenance.parent_skill_ids == (draft.skill_id,)
        (feedback,) = generator.requests[-1].feedback
        assert feedback.payload["feedback"] == "Too vague."
        assert feedback.metadata["n"] == 1
        parent = generator.requests[-1].parent
        assert parent is not None
        assert parent.skill_id == rejected.skill_id
        assert parent.content_digest == rejected.content_digest
        assert parent.lifecycle.state is SkillLifecycleState.REJECTED
        assert "skill.registered" in sink.names()


async def test_feedback_context_can_be_disabled() -> None:
    config = SkillManagerConfig(feedback_context_limit=0, require_human_approval=True)
    async with SkillManager(SkillManagerSetup(config=config)) as manager:
        generator = StaticGenerator(make_skill())
        draft = await manager.generate_skill(GenerateSkillRequest(generator=generator, input="x"))
        await manager.reject_skill(RejectSkillRequest(skill_id=draft.skill_id, feedback="No."))
        await manager.generate_skill(
            GenerateSkillRequest(generator=generator, input="x", parent_skill_id=draft.skill_id)
        )
        assert generator.requests[-1].feedback == ()


class NamedGenerator(StaticGenerator):
    @property
    def name(self) -> str:
        return "line\nbreak"


async def test_generator_output_is_validated(manager: SkillManager) -> None:
    with pytest.raises(SkillGenerationError, match="did not return a Skill"):
        await manager.generate_skill(
            GenerateSkillRequest(generator=StaticGenerator("nope"), input="x")
        )
    with pytest.raises(SkillGenerationError, match="generated Skill is invalid"):
        await manager.generate_skill(
            GenerateSkillRequest(generator=NamedGenerator(make_skill()), input="x")
        )


def _forge(**changes: Any) -> Skill:
    skill = make_skill()
    return Skill.model_construct(**{**dict(skill), **changes})


@pytest.mark.parametrize(
    "forged",
    [
        lambda skill: _forge(
            metadata=SkillMetadata.model_construct(
                name="Bad Name", version="1.0.0", description="x", tags=()
            )
        ),
        lambda skill: _forge(
            metadata=skill.metadata.model_construct(**{**dict(skill.metadata), "tags": (" x",)})
        ),
        lambda skill: _forge(resources=(SkillReference.model_construct(name="r", path="../x"),)),
        lambda skill: _forge(capabilities=(SkillCapability.model_construct(name="a b"),)),
        lambda skill: _forge(
            dependencies=(SkillDependency.model_construct(name="dep", version="nonsense"),)
        ),
        lambda skill: _forge(instructions=()),
    ],
)
async def test_forged_generator_output_is_revalidated_deeply(
    forged: Callable[[Skill], Any],
) -> None:
    config = SkillManagerConfig(require_human_approval=True)
    candidate = forged(make_skill())
    async with SkillManager(SkillManagerSetup(config=config)) as manager:
        with pytest.raises(SkillGenerationError, match="generated Skill is invalid"):
            await manager.generate_skill(
                GenerateSkillRequest(generator=StaticGenerator(candidate), input="x")
            )
        assert await manager.list_skills(SkillQuery()) == ()


def test_replace_revalidates_nested_models() -> None:
    skill = make_skill()
    forged = SkillCapability.model_construct(name="a b")
    with pytest.raises(ValidationError):
        skill.replace(capabilities=(forged,))


async def test_remove_skill(
    manager: SkillManager, source: MemorySource, sink: RecordingSink
) -> None:
    skill = await manager.register_skill(register(make_skill()))
    await manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    assert source.documents == {}
    assert sink.names()[-1] == "skill.removed"
    with pytest.raises(SkillNotFoundError):
        await manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))


async def test_rejected_revisions_are_retained(manager: SkillManager) -> None:
    pending = await manager.register_skill(
        register(make_skill(state=SkillLifecycleState.PENDING_APPROVAL))
    )
    await manager.reject_skill(RejectSkillRequest(skill_id=pending.skill_id, feedback="No."))
    with pytest.raises(SkillLifecycleError, match="retained"):
        await manager.remove_skill(RemoveSkillRequest(skill_id=pending.skill_id))
    with pytest.raises(SkillLifecycleError, match="only a PENDING_APPROVAL"):
        await manager.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id))


async def test_bundles_resolve_dependencies_and_prompts(sink: RecordingSink) -> None:
    async with SkillManager(SkillManagerSetup(observability_sink=sink)) as manager:
        base = await manager.register_skill(
            register(make_skill("base", prompts={"system": "Be brief."}))
        )
        root = await manager.register_skill(
            register(
                make_skill(
                    dependencies=(SkillDependency(name="base"),), prompts={"system": "Be brief."}
                )
            )
        )
        bundle = await manager.build_bundle(
            BuildBundleRequest(skills=("summarize-ticket",), metadata={"team": "ops"})
        )
        assert bundle.dependency_order == (base.skill_id, root.skill_id)
        assert bundle.metadata == {"team": "ops", "root_skill_ids": root.skill_id}
        assert bundle.prompts == {"system": "Be brief."}
        assert bundle.capabilities == {}
        assert (await manager.build_bundle(BuildBundleRequest(skills=(root,)))).skills == (
            bundle.skills
        )
        assert sink.names()[-1] == "skill.bundle.built"


async def test_bundle_roots_are_validated(manager: SkillManager) -> None:
    active = await manager.register_skill(register(make_skill(prompts={"style": "terse"})))
    pending = await manager.register_skill(
        register(make_skill("pending", state=SkillLifecycleState.PENDING_APPROVAL))
    )
    clash = await manager.register_skill(register(make_skill("clash", prompts={"style": "long"})))
    for roots, message in (
        (("Bad Name",), "bundle roots must be"),
        ((pending,), "not ACTIVE"),
        ((active, active.skill_id), "listed twice"),
        ((active, clash), "prompt 'style' differently"),
    ):
        with pytest.raises(SkillBundleError, match=message):
            await manager.build_bundle(BuildBundleRequest(skills=roots))


async def test_capabilities_require_a_runtime(manager: SkillManager) -> None:
    await manager.register_skill(register(make_skill(capabilities=("search",))))
    with pytest.raises(CapabilityResolutionError, match="no MCPRuntime"):
        await manager.build_bundle(BuildBundleRequest(skills=("summarize-ticket",)))


async def bundle_with(
    runtime: StaticMCPRuntime, names: tuple[str, ...], **config: Any
) -> tuple[SkillManager, Callable[[], Any]]:
    manager = SkillManager(
        SkillManagerSetup(mcp_runtime=runtime, config=SkillManagerConfig(**config))
    )
    skill = await manager.register_skill(register(make_skill(capabilities=names)))
    return manager, lambda: manager.build_bundle(BuildBundleRequest(skills=(skill,)))


async def test_capability_ranking_is_preserved_and_concurrency_bounded() -> None:
    names = tuple(f"tool-{index}" for index in range(6))
    candidates = [
        capability("other"),
        capability("ignored", "tool-0"),
        *(capability(name) for name in names),
    ]
    runtime = StaticMCPRuntime(candidates)
    manager, build = await bundle_with(
        runtime, names, capability_concurrency=2, capability_server_id="tools"
    )
    bundle = await build()
    assert bundle.capabilities["tool-0"] == (candidates[1],)
    assert bundle.capabilities["tool-1"] == (candidates[3],)
    assert runtime.max_in_flight == 2
    assert {request.server_id for request in runtime.requests} == {"tools"}
    await build()
    assert len(runtime.requests) == 6
    await manager.aclose()


async def test_capability_cache_eviction_and_disabling() -> None:
    names = ("alpha", "beta")
    runtime = StaticMCPRuntime([capability(name) for name in names])
    manager, build = await bundle_with(runtime, names, capability_cache_size=1)
    await build()
    await build()
    assert runtime.queries == ["alpha", "beta", "alpha"]
    await manager.aclose()
    runtime = StaticMCPRuntime([capability(name) for name in names])
    manager, build = await bundle_with(runtime, names, capability_cache_size=0)
    await build()
    await build()
    assert len(runtime.requests) == 4
    await manager.aclose()


class GatedRuntime(StaticMCPRuntime):
    def __init__(self, capabilities: list[Capability]) -> None:
        super().__init__(capabilities)
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def retrieve(self, request: RetrieveRequest) -> list[Capability]:
        self.started.set()
        await self.gate.wait()
        return await super().retrieve(request)


async def test_refresh_during_resolution_skips_the_cache() -> None:
    runtime = GatedRuntime([capability("alpha")])
    manager, build = await bundle_with(runtime, ("alpha",))
    first = asyncio.create_task(build())
    await runtime.started.wait()
    await refresh(manager)
    runtime.gate.set()
    await first
    await build()
    assert len(runtime.requests) == 2
    await manager.aclose()


@pytest.mark.parametrize(
    ("runtime", "message"),
    [
        (StaticMCPRuntime([capability("other")]), "'alpha' was not found"),
        (StaticMCPRuntime(error=MCPCapabilityRouterError("down")), "discovery failed for 'alpha'"),
    ],
)
async def test_capability_failures(runtime: StaticMCPRuntime, message: str) -> None:
    manager, build = await bundle_with(runtime, ("alpha",))
    with pytest.raises(CapabilityResolutionError, match=message):
        await build()
    await manager.aclose()


async def test_refresh_engine_outcomes(source: MemorySource) -> None:
    for outcome, error in (
        (RefreshError("boom"), "refresh-engine refresh failed"),
        (RefreshStatus.FAILED, "reported a failed"),
    ):
        engine = FakeRefreshEngine(outcome)
        async with SkillManager(SkillManagerSetup(refresh_engine=engine)) as manager:
            with pytest.raises(SkillSourceError, match=error):
                await refresh(manager)
    engine = FakeRefreshEngine(RefreshStatus.SUCCESS)
    sink = RecordingSink()
    async with SkillManager(
        SkillManagerSetup(sources=(source,), refresh_engine=engine, observability_sink=sink)
    ) as manager:
        result = await manager.refresh(RefreshRequest())
        assert result is not None
        assert result.status is RefreshStatus.SUCCESS
        assert sink.events[-1].attributes["external_engine"] is True
    async with SkillManager() as manager:
        assert await manager.refresh(RefreshRequest()) is None


async def test_healthy_sources_are_committed_when_another_fails() -> None:
    healthy, broken = MemorySource("healthy"), MemorySource("broken")
    skill = make_skill()
    healthy.put(skill)
    secret = "postgresql://admin:hunter2@db/skills"
    broken.script.always["load"] = SkillSourceError(f"cannot reach {secret}")
    async with SkillManager(SkillManagerSetup(sources=(healthy, broken))) as manager:
        with pytest.raises(SkillSourceError, match="healthy sources were retained: broken"):
            await refresh(manager)
        assert await manager.load(load(skill.skill_id)) == skill
        # A custom source's message is untrusted, so only its error type is reported.
        assert manager.source_errors == {"broken": "SkillSourceError"}


class EventSink(RecordingSink):
    def __init__(self, name: str) -> None:
        super().__init__()
        self.wanted = name
        self.seen = asyncio.Event()

    async def emit(self, event: SkillObservabilityEvent) -> None:
        await super().emit(event)
        if event.name == self.wanted:
            self.seen.set()


async def test_scheduled_refresh_runs_and_stops_on_close(source: MemorySource) -> None:
    sink = EventSink("skill.refresh.completed")
    engine = FakeRefreshEngine(RefreshStatus.SUCCESS)
    manager = SkillManager(
        SkillManagerSetup(sources=(source,), observability_sink=sink, refresh_engine=engine)
    )
    scheduler = await manager.schedule_refresh(
        ScheduleRefreshRequest(interval=3600, run_immediately=True, metadata={"job": "nightly"})
    )
    with pytest.raises(SkillGovernanceError, match="already running"):
        await manager.schedule_refresh(ScheduleRefreshRequest(interval=1))
    await sink.seen.wait()
    await manager.aclose()
    (request,) = engine.requests
    assert request.trigger is TriggerSource.SCHEDULED
    assert request.metadata == {"job": "nightly"}
    assert scheduler.state is SchedulerState.STOPPED


async def test_scheduler_stop_failures_are_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = SkillManager()
    scheduler = await manager.schedule_refresh(ScheduleRefreshRequest(interval=3600))
    real_stop = scheduler.stop

    async def stop() -> None:
        await real_stop()
        raise RuntimeError("stuck")

    monkeypatch.setattr(scheduler, "stop", stop)
    with pytest.raises(ExceptionGroup) as caught:
        await manager.aclose()
    (error,) = caught.value.exceptions
    assert "stuck" not in "".join(traceback.format_exception(caught.value))
    assert str(error) == (
        "RuntimeError raised by an injected component or library; its message is withheld"
    )


async def test_source_documents_are_isolated_and_synced() -> None:
    source, other = MemorySource(), MemorySource("other")
    good, edited, taken = make_skill("good"), make_skill("edited"), make_skill("taken")
    source.put(good, "good.yaml")
    source.put(edited, "edited.yaml")
    source.put(good, "copy.yaml")
    source.documents["broken.yaml"] = "a: ["
    source.errors["unreadable.yaml"] = "not valid UTF-8"
    other.put(taken, "taken.yaml")
    source.put(taken, "taken.yaml")
    async with SkillManager(SkillManagerSetup(sources=(other, source))) as manager:
        assert {skill.metadata.name for skill in await manager.list_skills(SkillQuery())} == {
            "good",
            "edited",
            "taken",
        }
        errors = dict(manager.source_errors)
        assert errors.pop(memory_key("unreadable.yaml")) == WITHHELD
        assert "malformed" in errors.pop(memory_key("broken.yaml"))
        assert "already provided by source 'memory'" in errors.pop(memory_key("good.yaml"))
        assert "already provided by source 'other'" in errors.pop(memory_key("taken.yaml"))
        assert errors == {}

        # An edited revision cannot overwrite the stored one; it is kept and reported.
        source.put(edited.replace(instructions=("Sneaky edit.",)), "edited.yaml")
        del source.documents["copy.yaml"], source.documents["good.yaml"]
        with pytest.raises(SkillSourceError):
            await refresh(manager)
        assert "immutable" in manager.source_errors[memory_key("edited.yaml")]
        assert await manager.load(load(edited.skill_id)) == edited
        assert good.skill_id not in {
            skill.skill_id for skill in await manager.list_skills(SkillQuery())
        }

        # A temporarily unreadable document keeps its last good revision.
        del source.documents["edited.yaml"]
        source.errors = {"edited.yaml": "cannot read the document: PermissionError"}
        with pytest.raises(SkillSourceError):
            await refresh(manager)
        assert await manager.load(load(edited.skill_id)) == edited
        source.errors = {}
        source.documents.pop("broken.yaml")
        source.documents.pop("taken.yaml")
        await refresh(manager)
        with pytest.raises(SkillNotFoundError):
            await manager.load(load(edited.skill_id))
        assert dict(manager.source_errors) == {}


async def test_document_lifecycle_may_only_advance(source: MemorySource) -> None:
    pending = make_skill(state=SkillLifecycleState.PENDING_APPROVAL)
    source.put(pending, "skill.yaml")
    async with SkillManager(SkillManagerSetup(sources=(source,))) as manager:
        assert await manager.load(load(pending.skill_id)) == pending
        active = pending.replace(lifecycle=pending.lifecycle.replace(state="ACTIVE"))
        source.put(active, "skill.yaml")
        await refresh(manager)
        assert await manager.load(load(pending.skill_id)) == active
        source.put(pending, "skill.yaml")
        await refresh(manager)
        assert await manager.load(load(pending.skill_id)) == active


async def test_removed_skills_are_not_dropped_twice(source: MemorySource) -> None:
    skill = make_skill()
    source.put(skill, "skill.yaml")
    shared = FlakyRegistry()
    first = SkillManager(SkillManagerSetup(sources=(source,), registry=shared))
    second = SkillManager(SkillManagerSetup(sources=(source,), registry=shared))
    assert await first.load(load(skill.skill_id)) == skill
    assert await second.load(load(skill.skill_id)) == skill
    await first.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
    await refresh(first)
    await refresh(second)
    assert await shared.all(SkillQuery()) == ()
    await first.aclose()
    await second.aclose()


class Normalizer(SkillValidator):
    def __init__(self, change: Callable[[Skill], Any]) -> None:
        self.change = change

    async def validate(self, skill: Skill) -> Skill:
        return self.change(skill)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda skill: "nope", "did not return a Skill"),
        (
            lambda skill: skill.model_construct(**{**dict(skill), "revision": 0}),
            "returned an invalid Skill",
        ),
        (lambda skill: skill.replace(revision=5), "may not change"),
        (lambda skill: skill.replace(skill_id=make_skill().skill_id), "may not change"),
    ],
)
async def test_validator_contract(change: Callable[[Skill], Any], message: str) -> None:
    async with SkillManager(SkillManagerSetup(validator=Normalizer(change))) as manager:
        with pytest.raises(SkillValidationError, match=message):
            await manager.register_skill(register(make_skill()))


async def test_validator_may_normalize_content() -> None:
    def tag(skill: Skill) -> Skill:
        return skill.replace(metadata=skill.metadata.replace(tags=("normalized",)))

    async with SkillManager(SkillManagerSetup(validator=Normalizer(tag))) as manager:
        skill = await manager.register_skill(register(make_skill()))
        assert skill.metadata.tags == ("normalized",)


async def test_observability_failures_are_bounded_and_never_raised() -> None:
    config = SkillManagerConfig(error_history_size=2)
    async with SkillManager(
        SkillManagerSetup(config=config, observability_sink=RecordingSink(fail=True))
    ) as manager:
        for name in ("a", "b", "c"):
            await manager.register_skill(register(make_skill(name)))
        assert manager.observability_errors == (
            "skill.registered: RuntimeError",
            "skill.registered: RuntimeError",
        )


async def test_registry_lookup_by_id_for_unknown_skill(manager: SkillManager) -> None:
    with pytest.raises(SkillNotFoundError):
        await manager.load(load(make_skill().skill_id))
    with pytest.raises(SkillNotFoundError):
        await manager.approve_skill(ApproveSkillRequest(skill_id=make_skill().skill_id))
    assert await manager.list_skills(SkillQuery(states=PENDING)) == ()
