"""Inject fully configured collaborators without losing downstream options.

Every downstream package is configured through its own request and config
objects, then injected into one `SkillManagerSetup`. Nothing here needs network
access: the LLM is a scripted LangChain fake, the embeddings are deterministic
and the OpenTelemetry exporters are in memory.
"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from _shared import sample_skill, show
from agxai import FailureMode, XAIConfig, XAIRuntime
from feedback_manager import ExecutionContext, FeedbackManager
from langchain_core.embeddings import DeterministicFakeEmbedding
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from mcp_capability_router import (
    CapabilityType,
    InMemoryRegistry,
    MCPRuntime,
    ResiliencePolicy,
    RuntimeConfig,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from refresh import CatalogResources, apply_refresh
from refresh_engine import (
    ContentHash,
    InMemoryStateStore,
    OverlapPolicy,
    RefreshConfig,
    RefreshEngine,
    RefreshEngineConfig,
    RefreshMode,
    RefreshRequest,
    RetryConfig,
    TimeoutConfig,
)
from retrievalloom import (
    Components,
    EngineConfig,
    EngineSetup,
    RetrievalConfig,
    RetrievalExecutionConfig,
    Scope,
)
from xstructured import EnvelopeSpec, ParserConfig

from skill_manager import (
    ApproveSkillRequest,
    BuildBundleRequest,
    DiscoverSkillsRequest,
    FilesystemSkillSource,
    FilesystemSkillSourceConfig,
    GenerateSkillRequest,
    InMemorySkillEvidence,
    InMemorySkillEvidenceConfig,
    InMemorySkillRegistry,
    RetrievalLoomDiscoveryConfig,
    RetrievalLoomDiscoveryProvider,
    Skill,
    SkillDiscoveryFilters,
    SkillLifecycleState,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
    SkillObservabilityEvent,
    SkillObservabilitySink,
    SkillOrigin,
    SkillQuery,
    SkillValidationError,
    SkillValidator,
)
from skill_manager.integrations.langchain import (
    LangChainEmbeddingConfig,
    LangChainEmbeddingModel,
    XStructuredSkillGenerator,
    XStructuredSkillGeneratorConfig,
)
from skill_manager.otel import OpenTelemetrySinkConfig, OpenTelemetrySkillObservabilitySink

DRAFT_FIELDS = {"metadata", "instructions", "dependencies", "capabilities", "resources", "prompts"}


class FanOutSink(SkillObservabilitySink):
    """Record event names locally and forward every event to OpenTelemetry."""

    def __init__(self, otel: OpenTelemetrySkillObservabilitySink) -> None:
        self.names: list[str] = []
        self._otel = otel

    async def emit(self, event: SkillObservabilityEvent) -> None:
        self.names.append(event.name)
        await self._otel.emit(event)

    async def aclose(self) -> None:
        await self._otel.aclose()


class NoExternalLinksValidator(SkillValidator):
    """Application policy: instructions may not point agents at external URLs."""

    async def validate(self, skill: Skill) -> Skill:
        if any("://" in line for line in skill.instructions):
            raise SkillValidationError("instructions may not reference external URLs")
        return skill


def scripted_generator() -> XStructuredSkillGenerator:
    draft = sample_skill().model_dump_json(include=DRAFT_FIELDS)
    model = GenericFakeChatModel(
        messages=iter([AIMessage(content=f"<xstructured>{draft}</xstructured>")])
    )
    return XStructuredSkillGenerator(
        XStructuredSkillGeneratorConfig(
            runnable=model,
            name="xstructured-review",
            options={
                "envelope": EnvelopeSpec(),
                "parser_config": ParserConfig(max_input_chars=200_000, require_envelope=True),
            },
        )
    )


def discovery_provider() -> RetrievalLoomDiscoveryProvider:
    embedding = LangChainEmbeddingModel(
        LangChainEmbeddingConfig(
            embeddings=DeterministicFakeEmbedding(size=32),
            dimensions=32,
            model_identity="deterministic-fake-32",
        )
    )
    return RetrievalLoomDiscoveryProvider(
        RetrievalLoomDiscoveryConfig(
            setup=EngineSetup(
                config=EngineConfig(retrieval=RetrievalConfig(default_top_k=5)),
                components=Components(embedding=embedding),
            ),
            scope=Scope(tenant_id="customization", namespace="examples", collection="skills"),
            candidate_pool_size=25,
            execution=RetrievalExecutionConfig(keyword=True, fuzzy=True, dense=True, timeout=5.0),
            ingest_batch_size=100,
        )
    )


async def main() -> None:
    spans = InMemorySpanExporter()
    traces = TracerProvider()
    traces.add_span_processor(SimpleSpanProcessor(spans))
    metrics = MeterProvider(metric_readers=[InMemoryMetricReader()])
    events = FanOutSink(
        OpenTelemetrySkillObservabilitySink(
            OpenTelemetrySinkConfig(
                tracer_provider=traces,
                meter_provider=metrics,
                instrumentation_name="skill-customization",
                counter_name="skill_customization.events",
                owns_providers=True,
            )
        )
    )
    feedback = FeedbackManager()
    mcp = MCPRuntime(
        RuntimeConfig(
            registry=InMemoryRegistry(),
            max_concurrency=4,
            resilience=ResiliencePolicy(operation_timeout=5.0),
        )
    )
    refresh = RefreshEngine(
        RefreshEngineConfig(
            source=CatalogResources(),
            operation=apply_refresh,
            fingerprint=ContentHash(),
            store=InMemoryStateStore(),
            config=RefreshConfig(
                max_concurrency=2,
                overlap_policy=OverlapPolicy.QUEUE,
                retry=RetryConfig(max_attempts=2),
                timeout=TimeoutConfig(overall=30.0),
            ),
        )
    )
    evidence = InMemorySkillEvidence(InMemorySkillEvidenceConfig(max_artifacts=1_000))
    xai = XAIRuntime(
        XAIConfig(
            application_id="skill-customization",
            tenant_id="example",
            failure_mode=FailureMode.STRICT,
            redact_emails=True,
        )
    )
    xai.plugins.add(evidence)
    discovery = discovery_provider()
    config = SkillManagerConfig(
        require_human_approval=True,
        capability_candidate_limit=10,
        capability_concurrency=4,
        capability_type=CapabilityType.TOOL,
        capability_server_id="tools",
        capability_filter=lambda capability: "deprecated" not in capability.tags,
        include_unhealthy_capabilities=False,
        feedback_context_limit=5,
        dependency_max_steps=10_000,
        error_history_size=20,
    )
    try:
        with TemporaryDirectory() as root:
            setup = SkillManagerSetup(
                config=config,
                sources=(
                    FilesystemSkillSource(
                        FilesystemSkillSourceConfig(root=Path(root), source_id="local")
                    ),
                ),
                registry=InMemorySkillRegistry(),
                discovery=discovery,
                validator=NoExternalLinksValidator(),
                feedback_manager=feedback,
                mcp_runtime=mcp,
                refresh_engine=refresh,
                xai_runtime=xai,
                observability_sink=events,
            )
            async with SkillManager(setup) as manager:
                pending = await manager.generate_skill(
                    GenerateSkillRequest(
                        generator=scripted_generator(),
                        input="Create a safe support-ticket summarizer.",
                        source_id="local",
                    )
                )
                approved = await manager.approve_skill(
                    ApproveSkillRequest(
                        skill_id=pending.skill_id,
                        reviewer="example-reviewer",
                        reason="Instructions remove personal data.",
                        metadata={"review_ticket": "REV-42"},
                        execution_context=ExecutionContext(
                            application_id="skill-customization",
                            tenant_id="example",
                            run_id="review-run-1",
                        ),
                        idempotency_key=f"approve-{pending.skill_id}",
                    )
                )
                matches = await manager.discover(
                    DiscoverSkillsRequest(
                        query="summarize a support ticket",
                        top_k=3,
                        filters=SkillDiscoveryFilters(name="summarize-ticket", version="1.0.0"),
                    )
                )
                bundle = await manager.build_bundle(
                    BuildBundleRequest(skills=(approved,), metadata={"channel": "support"})
                )
                await manager.refresh(
                    RefreshRequest(mode=RefreshMode.FULL, metadata={"reason": "example"})
                )
                agent_skills = await manager.list_skills(
                    SkillQuery(
                        states=frozenset({SkillLifecycleState.ACTIVE}),
                        origins=frozenset({SkillOrigin.AGENT}),
                    )
                )
                show(
                    "Injected collaborators",
                    {
                        "generator": approved.provenance.source,
                        "discovered": [skill.metadata.name for skill in matches],
                        "bundle_metadata": bundle.metadata,
                        "active_agent_skills": len(agent_skills),
                        "events": events.names,
                        "evidence_artifacts": len(evidence.artifacts),
                    },
                )
    finally:
        await events.aclose()
        await discovery.aclose()
        await feedback.aclose()
        await mcp.close()
        await refresh.close()
        await xai.close()
    show("OpenTelemetry spans", len(spans.get_finished_spans()))


if __name__ == "__main__":
    asyncio.run(main())
