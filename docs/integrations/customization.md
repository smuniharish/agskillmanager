# Downstream customization

Inject fully built collaborators instead of copying their configuration into a
wrapper. Your stores, policies, plugins and pools remain the same objects.
Injected collaborators remain caller-owned.

## Runtime packages

| Package | Integration | Customizable downstream surfaces |
|---|---|---|
| feedback-manager | `SkillManagerSetup(feedback_manager=FeedbackManager(...))` | Store, router, correlator, provenance, lifecycle/redaction/failure policies, observability, learning engine/job store/scope/change source |
| mcp-capability-router | `SkillManagerSetup(mcp_runtime=MCPRuntime(RuntimeConfig(...)))` plus `SkillManagerConfig(capability_type=..., capability_server_id=..., capability_filter=..., include_unhealthy_capabilities=...)` | Registry/retriever, concurrency, resilience, interceptors, metrics, state-store factory, tracing/telemetry; transport/auth/client options through `RegisterServerRequest` |
| refresh-engine | `SkillManagerSetup(refresh_engine=RefreshEngine(RefreshEngineConfig(...)))`; `refresh(RefreshRequest(...))` | Resource source, operation, fingerprint, store, config (concurrency, overlap, failure, retry, timeout) and events |
| agxai | `SkillManagerSetup(xai_runtime=XAIRuntime(...))` (mandatory evidence: `STRICT` or `FAIL_CLOSED`, at least one plugin) | Config, registry of storage/observability/explanation/attribution/policy collaborators, plugins, state capture and tenant/application/graph identity |
| retrievalloom | `SkillManagerSetup(discovery=RetrievalLoomDiscoveryProvider(RetrievalLoomDiscoveryConfig(engine=... or setup=EngineSetup(...), scope=..., candidate_pool_size=..., execution=..., claims=..., principal=..., ingest_batch_size=...)))` | Embedding model, reranker, NLI, tokenizer, keyword/fuzzy/sparse indexes, vector and metadata stores, fusion, cache, access policy, provenance recorder; engine, retrieval execution and ingestion config |
| xstructured (`langchain`) | `XStructuredSkillGenerator(XStructuredSkillGeneratorConfig(runnable=..., repair=..., name=..., options={...}))` | Runnable, repair, parser/repair configs, renderers, extractors, recovery, decoder and observer options accepted by xstructured |
| LangChain Core (`langchain`) | `LangChainEmbeddingModel(LangChainEmbeddingConfig(embeddings=..., dimensions=..., model_identity=..., version=...))`; generator runnable | Any embeddings/runnable implementation and its provider-specific configuration |
| psycopg (`postgres`) | `PostgresSkillSource(PostgresSkillSourceConfig(...))` / `PostgresSkillRegistry(PostgresSkillRegistryConfig(...))` with a prebuilt pool | Connection/auth/TLS, sizing, timeouts, table/source identity, pool ownership |
| OpenTelemetry (`otel`) | `OpenTelemetrySkillObservabilitySink(OpenTelemetrySinkConfig(...))` with tracer/meter or providers | Sampling, processors/readers/exporters/resources, instrumentation name, counter name, ownership |

Pydantic, PyYAML and packaging supply data validation, safe serialization and
version constraints, not application runtimes needing a second store/policy facade.

## Package-owned seams

Async ABCs: `SkillSource`, `SkillRegistry`, `SkillValidator`, `SkillGenerator`,
`DiscoveryProvider`, `SkillObservabilitySink`. Semantic search, reranking and NLI
reuse RetrievalLoom's `EmbeddingModelABC`, `RerankerABC` and `NLIABC`.

```python
from feedback_manager import FeedbackManager
from skill_manager import SkillLifecycleState, SkillManager, SkillManagerSetup, SkillQuery


async def use_custom_feedback(store):
    feedback = FeedbackManager(store=store, learning=False)
    try:
        async with SkillManager(SkillManagerSetup(feedback_manager=feedback)) as manager:
            return await manager.list_skills(
                SkillQuery(states=frozenset({SkillLifecycleState.PENDING_APPROVAL}))
            )
    finally:
        await feedback.aclose()
```

A feedback manager with a persistent store is also what makes agent approvals
verifiable after a restart (see [Governance](../guide/governance.md#persistence-and-restarts)).

Configure learning artifact/vector/graph storage through feedback-manager's
learning engine, then inject that manager. For external scheduling call `refresh`
from your chosen scheduler, or use `schedule_refresh(ScheduleRefreshRequest(...))`. No downstream configuration is reconstructed.

See the runnable [customization matrix](https://github.com/smuniharish/agskillmanager/blob/master/examples/customization_matrix.py).
