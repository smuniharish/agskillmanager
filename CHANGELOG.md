# Changelog

## 3.0.0

Every public entry point now takes one validated input object, matching the
request-object APIs of the new major releases of the first-party dependencies.

- `SkillManager(SkillManagerSetup(...))`: policy (`config`) and every collaborator
  (`sources`, `registry`, `discovery`, `validator`, `feedback_manager`, `mcp_runtime`,
  `refresh_engine`, `xai_runtime`, `observability_sink`) live in one frozen model,
  exposed as `manager.setup`. Duplicate source IDs fail at construction.
- Operations take frozen request models from `skill_manager.requests` (all
  re-exported from `skill_manager`): `LoadSkillRequest`, `DiscoverSkillsRequest` with
  typed `SkillDiscoveryFilters`, `RegisterSkillRequest`, `GenerateSkillRequest`,
  `ApproveSkillRequest`, `RejectSkillRequest`, `SkillQuery`, `BuildBundleRequest`,
  `ScheduleRefreshRequest`, `ResolveDependenciesRequest`, `SkillYamlDocument` and
  `SkillLookup`. `refresh` takes a refresh-engine `RefreshRequest`.
- Invalid input now fails when the request is built, with `pydantic.ValidationError`
  (unknown filter keys, `top_k < 1`, credential-like review metadata keys, blank
  rejection feedback, an empty bundle).
- Components take one config object: `RetrievalLoomDiscoveryConfig`,
  `FilesystemSkillSourceConfig`, `PostgresSkillSourceConfig`,
  `PostgresSkillRegistryConfig`, `OpenTelemetrySinkConfig`, `LangChainEmbeddingConfig`
  and `XStructuredSkillGeneratorConfig`.

### More downstream customization

- RetrievalLoom: pass a full `EngineSetup` (config, components, resources, engine ID),
  per-retrieval `RetrievalExecutionConfig` (channels, fusion, timeout), access
  `claims`, a `principal` and `ingest_batch_size`. The batch size defaults to the
  engine's `max_documents_per_call` limit instead of a fixed 100.
- mcp-capability-router: `SkillManagerConfig` adds `capability_type`,
  `capability_server_id`, `capability_filter` and `include_unhealthy_capabilities`,
  forwarded in every `RetrieveRequest`.
- feedback-manager: `ApproveSkillRequest`/`RejectSkillRequest` forward an
  `ExecutionContext` and an `idempotency_key` with the review event.
- refresh-engine: `ScheduleRefreshRequest` sets the scheduled `RefreshMode`, metadata
  and an `EventPublisher`; `refresh` accepts any `RefreshRequest`.
- `BuildBundleRequest.metadata` is merged into `SkillBundle.metadata`.
- OpenTelemetry: `instrumentation_name` and `counter_name`.
- xstructured: `XStructuredSkillGeneratorConfig.options` forwards any other
  `with_xstructured_output` option (`parser_config`, `repair_config`,
  `inject_instructions`, `observer`, ...).
- `SkillRegistry.all(SkillQuery)` filters by origin as well as state; the PostgreSQL
  registry does both in SQL.

### Dependencies

- Raised to the latest releases: agxai 2.0.1, feedback-manager 0.3.1,
  mcp-capability-router 3.0.0, refresh-engine 2.0.0, retrievalloom 1.0.0,
  pydantic 2.14.4, packaging 26.4, pyyaml 6.0.4; `langchain` extra: langchain-core
  1.8.5, xstructured 1.0.1; `otel` extra: OpenTelemetry 1.45.3; every dependency
  group and the `uv_build` backend.

### Breaking changes

- Removed `matches_filters` and `validate_filters`; use `SkillDiscoveryFilters` and
  `DiscoverSkillsRequest.matches`.
- `DiscoveryProvider.discover(request)`, `SkillRegistry.by_name(lookup)` and
  `SkillRegistry.all(query)` take request objects; update custom implementations.
- `skill_manager._xai.record_decision` takes agxai `EvidenceInput` and `DecisionInput`.

| 2.x | 3.0 |
|---|---|
| `SkillManager(sources=[source], config=config)` | `SkillManager(SkillManagerSetup(sources=(source,), config=config))` |
| `manager.load("name", version="1.0.0")` | `manager.load(LoadSkillRequest(name_or_skill_id="name", version="1.0.0"))` |
| `manager.discover("q", top_k=3, filters={"tag": "t"})` | `manager.discover(DiscoverSkillsRequest(query="q", top_k=3, filters=SkillDiscoveryFilters(tag="t")))` |
| `manager.register_skill(skill, source_id="s")` | `manager.register_skill(RegisterSkillRequest(skill=skill, source_id="s"))` |
| `manager.generate_skill(generator, input)` | `manager.generate_skill(GenerateSkillRequest(generator=generator, input=input))` |
| `manager.approve_skill(skill_id, reviewer="r")` | `manager.approve_skill(ApproveSkillRequest(skill_id=skill_id, reviewer="r"))` |
| `manager.reject_skill(skill_id, feedback="f")` | `manager.reject_skill(RejectSkillRequest(skill_id=skill_id, feedback="f"))` |
| `manager.list_skills(states=[...], origins=[...])` | `manager.list_skills(SkillQuery(states=frozenset(...), origins=frozenset(...)))` |
| `manager.build_bundle([skill])` | `manager.build_bundle(BuildBundleRequest(skills=(skill,)))` |
| `manager.refresh(metadata={...})` | `manager.refresh(RefreshRequest(metadata={...}))` |
| `manager.schedule_refresh(60, run_immediately=True)` | `manager.schedule_refresh(ScheduleRefreshRequest(interval=60, run_immediately=True))` |
| `FilesystemSkillSource("skills")` | `FilesystemSkillSource(FilesystemSkillSourceConfig(root=Path("skills")))` |
| `RetrievalLoomDiscoveryProvider(components=Components(embedding=m))` | `RetrievalLoomDiscoveryProvider(RetrievalLoomDiscoveryConfig(setup=EngineSetup(components=Components(embedding=m))))` |
| `PostgresSkillRegistry(pool, table="t")` | `PostgresSkillRegistry(PostgresSkillRegistryConfig(pool=pool, table="t"))` |
| `OpenTelemetrySkillObservabilitySink(tracer_provider=p)` | `OpenTelemetrySkillObservabilitySink(OpenTelemetrySinkConfig(tracer_provider=p))` |
| `LangChainEmbeddingModel(embeddings, dimensions=8)` | `LangChainEmbeddingModel(LangChainEmbeddingConfig(embeddings=embeddings, dimensions=8))` |
| `XStructuredSkillGenerator(model, repair=r)` | `XStructuredSkillGenerator(XStructuredSkillGeneratorConfig(runnable=model, repair=r))` |
| `parse_skill_yaml(text)` | `parse_skill_yaml(SkillYamlDocument(content=text))` |
| `resolve_dependencies(roots, catalog)` | `resolve_dependencies(ResolveDependenciesRequest(roots=roots, catalog=catalog))` |

## 2.0.0

Skill discovery now runs on [RetrievalLoom](https://pypi.org/project/retrievalloom/).

- Added `RetrievalLoomDiscoveryProvider`, the new default `SkillManager` discovery
  provider: keyword, typo-tolerant fuzzy and BM25 search out of the box, with optional
  dense embeddings, reranking, NLI and durable stores through RetrievalLoom `Components`.
  Filters run inside the engine; re-indexing only ingests changed Skills.
- Added `DiscoveryProvider.aclose()`; `SkillManager.aclose()` closes the default
  provider it creates.
- Added `skill_manager.integrations.langchain.LangChainEmbeddingModel`.
- Added `examples/local_models_discovery.py` (bge-m3, bge-reranker-v2-m3, NLI) and the
  `models` dependency group (sentence-transformers 6.3+, transformers 5.23+).
- Raised minimum versions to the latest compatible releases (agxai 1.0.3,
  mcp-capability-router 1.0.2, refresh-engine 1.0.1; `langchain` extra:
  langchain-core 1.8.2, xstructured 1.0.1; `postgres` extra: psycopg 3.3.9).
- Documentation: Mermaid architecture diagram and a list of Agent Skills published
  by the first-party dependencies.

### Breaking changes

- Removed `SkillRetriever`, `SkillReranker`, `RetrievedSkill`, `LexicalSkillRetriever`,
  `SemanticSkillRetriever`, `ScoreSkillReranker` and `PipelineDiscoveryProvider`.
  Use `RetrievalLoomDiscoveryProvider`; pass custom models as RetrievalLoom
  `EmbeddingModelABC`/`RerankerABC` components.
- Removed `skill_manager.integrations.langchain.LangChainEmbedder`; use
  `LangChainEmbeddingModel(embeddings, dimensions=...)`.
- `retrievalloom` is a core dependency, and it supports Python 3.12–3.14, so
  Python 3.15 is no longer supported.
- Initial indexing is slower than the 1.x in-memory lexical index (about 104 s for
  10,000 Skills in the benchmark), because ingestion is durable and idempotent. Index
  once at startup; later re-indexing ingests only changes. See `docs/benchmarks.md`.

| 1.x | 2.0 |
|---|---|
| `PipelineDiscoveryProvider()` | `RetrievalLoomDiscoveryProvider()` |
| `PipelineDiscoveryProvider(SemanticSkillRetriever(embedder))` | `RetrievalLoomDiscoveryProvider(components=Components(embedding=model))` |
| `PipelineDiscoveryProvider(retriever, reranker=reranker)` | `RetrievalLoomDiscoveryProvider(components=Components(embedding=..., reranker=...))` |
| `LangChainEmbedder(embeddings)` | `LangChainEmbeddingModel(embeddings, dimensions=n)` |

## 1.0.0

- Framework-agnostic async Skill lifecycle and ABC extension points.
- Governed generation, approval, rejection, revision lineage and feedback.
- Deterministic dependency bundles and bounded discovery/capability resolution.
- Injectable feedback, MCP, refresh and agxai runtimes.
- Optional LangChain/xstructured, PostgreSQL and OpenTelemetry integrations.
- Contract suites, typed distribution, Python 3.12–3.15 CI.
- Zensical documentation, executable examples and portable Agent Skills.
