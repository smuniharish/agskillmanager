# Discovery and dependencies

`RetrievalLoomDiscoveryProvider` is the default discovery provider. It indexes
each active Skill as one [RetrievalLoom](https://retrievalloom.readthedocs.io/)
document (ID = Skill ID, text = `skill_document(skill)`) and runs RetrievalLoom's
keyword, typo-tolerant fuzzy and BM25 search in memory, with no model download
or network access. Re-indexing ingests only new or changed Skills and deletes
Skills that are no longer active.

Exact filters are a `SkillDiscoveryFilters(name=..., version=..., tag=..., capability=...)`
passed as `DiscoverSkillsRequest(query=..., top_k=..., filters=...)`. They are stored
as document metadata and applied inside the engine; every result is checked again
with `request.matches(skill)` against the indexed catalog, so inactive, filtered-out
or unknown documents are never returned. Unknown filter fields and `top_k < 1` raise
`pydantic.ValidationError` when the request is built. Empty queries return the active,
filtered Skills ordered by Skill ID. `candidate_pool_size` sets the minimum number
of engine results requested before trimming to `top_k`.

## Semantic search, reranking and persistence

`RetrievalLoomDiscoveryProvider` takes one `RetrievalLoomDiscoveryConfig`. Pass a
RetrievalLoom `EngineSetup` (config, `Components` and resources) or a configured
`RetrievalEngine` to add dense semantic search, a cross-encoder reranker, NLI, or
durable SQLite/PostgreSQL metadata and Qdrant vectors:

```python
from retrievalloom import Components, EngineSetup, RetrievalExecutionConfig, Scope
from skill_manager import (
    DiscoverSkillsRequest,
    RetrievalLoomDiscoveryConfig,
    RetrievalLoomDiscoveryProvider,
    SkillDiscoveryFilters,
    SkillManager,
    SkillManagerSetup,
)

discovery = RetrievalLoomDiscoveryProvider(
    RetrievalLoomDiscoveryConfig(
        setup=EngineSetup(
            components=Components(embedding=my_embedding_model, reranker=my_reranker)
        ),
        scope=Scope(tenant_id="support", collection="skills"),
        candidate_pool_size=25,
        execution=RetrievalExecutionConfig(dense=True, reranking=True, timeout=5.0),
    )
)
async with SkillManager(SkillManagerSetup(discovery=discovery)) as manager:
    matches = await manager.discover(
        DiscoverSkillsRequest(
            query="get my money back", top_k=3, filters=SkillDiscoveryFilters(tag="billing")
        )
    )
await discovery.aclose()
```

`execution`, `claims` and `principal` are sent with every retrieval;
`ingest_batch_size` overrides the engine's per-call ingestion limit.

Implement `retrievalloom.contracts.models.EmbeddingModelABC`, `RerankerABC` or
`NLIABC` for your own models; with the `langchain` extra,
`skill_manager.integrations.langchain.LangChainEmbeddingModel` adapts any
LangChain ``Embeddings`` through `LangChainEmbeddingConfig(embeddings=..., dimensions=...)`.
`examples/local_models_discovery.py` wires local bge-m3,
bge-reranker-v2-m3 and NLI models. Engine, ingestion and retrieval failures are
raised as `SkillDiscoveryError`.

A provider that creates its engine (from `setup` or the defaults) closes it in
`aclose`; an injected `engine` stays open for its owner. `SkillManager` closes the
default provider it creates and leaves an injected provider open. Use
`scope=Scope(...)` to keep Skills in their own tenant and collection when sharing an engine.

Implement `DiscoveryProvider` (`index(IndexSkillsRequest)` and
`discover(DiscoverSkillsRequest)`) to replace RetrievalLoom entirely. Provider
output is not trusted: the manager keeps only `ACTIVE` Skills from its own catalog
that match the request, removes duplicates and caps the result at `top_k`.

## Dependencies

Requirements use PEP 440 constraints such as `>=1,<2`, or `*` (the default; an
empty version is invalid). Resolution prefers the highest matching active version
and backtracks when another branch constrains it. One revision is selected per
name. Cycles report their path; missing or conflicting requirements raise errors.
Bundle order is deterministic, dependencies before dependents.

Backtracking is bounded: resolution gives up with `SkillDependencyError` after
`max_steps` candidate selections (`SkillManagerConfig.dependency_max_steps` for
bundles, `ResolveDependenciesRequest(roots=..., catalog=..., max_steps=...)` for the
public `resolve_dependencies`; default 100,000). Roots must be 1 to 100 distinct
`ACTIVE` Skills.

## MCP capabilities

Inject a fully configured `MCPRuntime(RuntimeConfig(...))` through
`SkillManagerSetup(mcp_runtime=...)`. Each required capability is resolved with one
mcp-capability-router `RetrieveRequest` limited by `capability_candidate_limit`
and narrowed by the `SkillManagerConfig` options `capability_type`,
`capability_server_id`, `capability_filter` and `include_unhealthy_capabilities`.
Distinct requirements of one bundle resolve concurrently, at most
`capability_concurrency` (default 8) at a time. Requirements match exact names or
IDs; the router's best-first ranking is preserved, so the first ranked match wins.
Results use a bounded LRU invalidated by refresh. Transport, execution and access
controls belong to the runtime and application.
