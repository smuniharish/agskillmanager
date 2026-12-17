# Changelog

## 3.0.1

- Generators receive parent Skill content without reviewer attribution or
  decision reasons. Only tenant-scoped feedback supplies review text.
- Imported approvals must match the reviewer and reason in the recorded
  approval as well as the Skill ID, revision and content digest.
- Feedback events are validated at every Feedback Manager boundary (submission, replay,
  evidence and rejection queries): tenant scope is enforced exactly, malformed or
  non-`FeedbackEvent` responses are rejected, and generation only sees rejection
  feedback matching its tenant, skill, category, status and source.
- `SkillFeedback.payload` and `.metadata` reject credential-like keys recursively.
- Corrected the `error_history_size` documentation: it retains observability sink
  failures only.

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

### Security and correctness hardening

- Tenant isolation of rejection feedback: `GenerateSkillRequest` accepts an
  `execution_context`, and the parent's rejections passed to a generator are those
  of its tenant only (only unscoped ones without a tenant), with the limit applied
  within the tenant. The context is forwarded to the generator
  (`SkillGenerationRequest.execution_context`) and correlates the AGXAI run.
- Approvals are bound to the reviewed Skill: the feedback event must target the
  `skill_id` and record its `skill_revision` and `content_digest` (SHA-256 of the
  canonical document). Changed instructions, a bumped revision or a reused approval ID
  no longer authorize anything; unverifiable agent Skills are held at
  `PENDING_APPROVAL`. Caller metadata cannot set these reserved keys, and an
  idempotency key replaying an already-handled event is refused.
- Governance invariants are enforced on every `Skill`: approval and rejection evidence
  are mutually exclusive, `REJECTED` requires `rejection_event_id`, approval evidence
  requires `ACTIVE`.
- Registry writes use compare-and-swap: `remove(skill)` and
  `replace_lifecycle(LifecycleTransition(previous=..., current=...))` fail with
  `SkillConflictError` if another writer changed the Skill, in memory and in
  PostgreSQL (atomic SQL, `version_key` column for PEP 440-equal versions). A
  `skill_id` keeps its name and version forever; revisions only move forward.
- Source writes are conditional: `SkillSource.save(SaveSkillDocumentRequest)` and
  `delete(DeleteSkillDocumentRequest)` change a document only if it is still the
  exact `expected` document, under a lock shared by every process (`filelock` on the
  filesystem directory, a transaction-scoped advisory lock in PostgreSQL). Stale
  managers and create/create races get `SkillConflictError` instead of overwriting
  newer work; repeating an applied write is a no-op.
- Every mutation compensates on failure by restoring the exact previous document
  (also after partial writes, such as a failed directory sync after the rename) and
  reverting the lifecycle by CAS; a registry write that failed but was applied is
  completed instead. If compensation also fails, the new `SkillRollbackError` (an
  `ExceptionGroup`) carries the original error first.
- Source limits (`max_document_bytes`, `max_documents`) are enforced before writing,
  under the source lock, raising the new `SkillSourceLimitError`; rewriting an
  existing document is allowed at capacity.
- Approvals and rejections are resumable: a retry after a failed acknowledge, mark
  handled, store write, resolve or reject finishes the same feedback event, without
  duplicate evidence; a cancelled decision that was applied is still closed.
- Loaded `REJECTED` documents must carry verified rejection evidence (matching Skill
  ID, revision, digest, reviewer, human source and closed `REJECTED` status); the new
  `SkillManagerConfig.retain_unverified_rejections` sets the policy for events
  missing from, or unreadable in, the feedback store.
- Error messages of injected components and third-party libraries are withheld at
  every public boundary (manager, PostgreSQL stores, filesystem source, discovery
  provider, OpenTelemetry sink): the category is kept and the whole
  `__cause__`/`__context__` chain and exception-group members are scrubbed, so
  formatted tracebacks, logs, events and evidence never contain a foreign message.
- `FilesystemSkillSource` checks every document on each read, save and delete, so
  a second file declaring a Skill ID is detected even when the first was cached;
  no operation acts on an ambiguous Skill, and an unreadable file that may hold
  the Skill fails the operation instead of being skipped.
- A registry write without a source is reconciled like any other: an error after
  the write committed completes the registration, a concurrent change is a
  `SkillConflictError`, and an unreadable outcome is a `SkillRollbackError`.
- AGXAI evidence/decision pairs carry an `operation_key`; a retry in a caller's
  run records only what is missing, never duplicate evidence or decisions.
- Source loading records each source's outcome (accepted, retained, removed and
  rejected documents by reason, and a digest of the resulting Skill IDs).
- `RetrievalLoomDiscoveryProvider.aclose()` waits for in-flight discovery and
  indexing, rejects new calls and closes an owned engine once.
- Every model revalidates instances, so `model_construct`-built invalid nested
  models returned by generators or validators are refused.
- Cancellation: a started mutation runs to completion and then re-raises
  `CancelledError`, so stores never stay half-written.
- `aclose()` is idempotent, waits for in-flight operations, closes every owned resource
  even when some fail or are cancelled (failures raised together) and leaves injected
  collaborators open; later calls raise `SkillManagerClosedError`. Concurrent calls
  share one attempt, including one that fails at once, and a cancelled caller never
  abandons the shutdown of the others.
- `OpenTelemetrySkillObservabilitySink.aclose()` retries only the providers that
  failed, handles a provider shared by traces and metrics once, treats a timed-out
  flush as a failure and drops events once closing starts.
- Models are deeply immutable (`FrozenDict` mappings); `Skill.replace(...)` revalidates.
  Credential-like keys are rejected at any depth, including lists of lists, without
  echoing values. URLs carrying credentials or token query parameters are rejected.
- Strict YAML: duplicate keys are rejected at every level. `FilesystemSkillSource`
  reports errors per document (oversize, invalid UTF-8, malformed YAML, duplicate
  IDs, symlinks), bounds document size and count, and writes atomically.
- One owner per `skill_id`: a Skill claimed by two sources is reported as a source
  error instead of being owned nondeterministically.
- Dependency resolution is iterative (no recursion limit), deterministic and bounded by
  `ResolveDependenciesRequest.max_steps` / `SkillManagerConfig.dependency_max_steps`;
  roots must be `ACTIVE` and unique; an empty version specifier is invalid (use `*`).
- Discovery output from any provider is validated at the manager (active catalog
  Skills only, deduplicated, at most `top_k`); provider initialization is serialized.
- Capability resolution is bounded by `SkillManagerConfig.capability_concurrency` and
  keeps the router's ranking (first ranked match wins).
- Skill IDs are real ULIDs (`sk_` + 48-bit time + 80-bit randomness).
- `source_errors` and `observability_errors` never contain backend exception text.
- `optional_import` distinguishes a missing extra from a broken installation.
- LangChain embeddings are checked for count, dimensions and finite values.
- Pending Skills are persisted to their source, so the review queue survives restarts.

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
- xstructured: `XStructuredSkillGeneratorConfig.options` forwards parser and
  runnable options (`parser_config`, `repair_config`,
  `inject_instructions`, `observer`, ...).
- `SkillRegistry.all(SkillQuery)` filters by origin as well as state; the PostgreSQL
  registry does both in SQL.

### Dependencies

- Refreshed the PyPI dependencies and lockfile, including every extra, development
  group and the `uv_build` backend. The core now uses agxai 2.0.2,
  feedback-manager 0.4.0, mcp-capability-router 3.0.1, refresh-engine 3.0.0
  and retrievalloom 1.1.0.
- Dropped the DeepAgents example and the `tenacity` override: google-genai (pulled in
  only by DeepAgents) required `tenacity<9.2.0`, while refresh-engine requires
  `tenacity>=9.2.1`, so the combination is unsupported. The lock now resolves without
  overrides.
- Added a multi-stage, non-root `Containerfile` (Podman/Docker) and a manual
  live-integration workflow.

### Breaking changes

- Removed `matches_filters` and `validate_filters`; use `SkillDiscoveryFilters` and
  `DiscoverSkillsRequest.matches`.
- `DiscoveryProvider.discover(request)`, `SkillRegistry.by_name(lookup)` and
  `SkillRegistry.all(query)` take request objects; update custom implementations.
- `skill_manager._xai.record_decision` takes agxai `EvidenceInput` and `DecisionInput`.
- `SkillSource.load()` returns `SkillSourceSnapshot(documents, errors)`; sources add
  `read(SkillRef)` and take conditional `save(SaveSkillDocumentRequest)` and
  `delete(DeleteSkillDocumentRequest)` (see `StoredSkillDocument`, `SourceLimits`,
  `SourceCapacityCheck`); `SkillSourceContract.make_source(limits)` receives
  `SourceLimits`; `SkillRegistry.get(SkillRef)`, CAS
  `SkillRegistry.remove(skill)` and `replace_lifecycle(LifecycleTransition)`;
  `DiscoveryProvider.index(IndexSkillsRequest)`.
- Removed `list_pending_skills` (use `list_skills(SkillQuery(states=...))`),
  `DefaultSkillValidator` and `is_skill_id`. `list_skills` and `refresh` require their
  request. `setup` and `config` are read-only; `observability_errors` holds strings.
- PostgreSQL tables created by 2.x gain a `version_key` column (PEP 440-normalized
  version) on first use; existing rows are backfilled in the same transaction, and
  the one-active-Skill-per-version index uses it. Two 2.x rows that were active with
  PEP 440-equal versions (for example `1.0` and `1.0.0`) make the migration fail;
  deactivate one first.

| 2.x | 3.0 |
|---|---|
| `SkillManager(sources=[source], config=config)` | `SkillManager(SkillManagerSetup(sources=(source,), config=config))` |
| `manager.load("name", version="1.0.0")` | `manager.load(LoadSkillRequest(name_or_skill_id="name", version="1.0.0"))` |
| `manager.discover("q", top_k=3, filters={"tag": "t"})` | `manager.discover(DiscoverSkillsRequest(query="q", top_k=3, filters=SkillDiscoveryFilters(tag="t")))` |
| `manager.register_skill(skill, source_id="s")` | `manager.register_skill(RegisterSkillRequest(skill=skill, source_id="s"))` |
| `manager.generate_skill(generator, input)` | `manager.generate_skill(GenerateSkillRequest(generator=generator, input=input))` |
| `manager.approve_skill(skill_id, reviewer="r")` | `manager.approve_skill(ApproveSkillRequest(skill_id=skill_id, reviewer="r"))` |
| `manager.reject_skill(skill_id, feedback="f")` | `manager.reject_skill(RejectSkillRequest(skill_id=skill_id, feedback="f"))` |
| `manager.list_pending_skills()` | `manager.list_skills(SkillQuery(states=frozenset({SkillLifecycleState.PENDING_APPROVAL})))` |
| `manager.remove_skill(skill_id)` | `manager.remove_skill(RemoveSkillRequest(skill_id=skill_id))` |
| `registry.get(skill_id)` / `source.delete(skill_id)` | `registry.get(SkillRef(skill_id=skill_id))` / `source.delete(DeleteSkillDocumentRequest(skill_id=skill_id, expected=document))` |
| `manager.list_skills(states=[...], origins=[...])` | `manager.list_skills(SkillQuery(states=frozenset(...), origins=frozenset(...)))` |
| `manager.build_bundle([skill])` | `manager.build_bundle(BuildBundleRequest(skills=(skill,)))` |
| `manager.refresh()` / `manager.refresh(metadata={...})` | `manager.refresh(RefreshRequest(metadata={...}))` |
| `manager.schedule_refresh(60, run_immediately=True)` | `manager.schedule_refresh(ScheduleRefreshRequest(interval=60, run_immediately=True))` |
| `FilesystemSkillSource("skills")` | `FilesystemSkillSource(FilesystemSkillSourceConfig(root=Path("skills")))` |
| `RetrievalLoomDiscoveryProvider(components=Components(embedding=m))` | `RetrievalLoomDiscoveryProvider(RetrievalLoomDiscoveryConfig(setup=EngineSetup(components=Components(embedding=m))))` |
| `PostgresSkillRegistry(pool, table="t")` | `PostgresSkillRegistry(PostgresSkillRegistryConfig(pool=pool, table="t"))` |
| `OpenTelemetrySkillObservabilitySink(tracer_provider=p)` | `OpenTelemetrySkillObservabilitySink(OpenTelemetrySinkConfig(tracer_provider=p))` |
| `LangChainEmbeddingModel(embeddings, dimensions=8)` | `LangChainEmbeddingModel(LangChainEmbeddingConfig(embeddings=embeddings, dimensions=8))` |
| `XStructuredSkillGenerator(model, repair=r)` | `XStructuredSkillGenerator(XStructuredSkillGeneratorConfig(runnable=model, repair=r))` |
| `parse_skill_yaml(text)` | `parse_skill_yaml(SkillYamlDocument(content=text))` |
| `resolve_dependencies(roots, catalog)` | `resolve_dependencies(ResolveDependenciesRequest(roots=roots, catalog=catalog))` |

### Source isolation and secret protection

- `source_errors`, refresh errors, logs and events never carry a custom source's
  locator or error text: locators become `document-<sha256 prefix>` and reasons are
  withheld. Errors of injected components are reduced to their type everywhere,
  including `aclose()` failures.
- Snapshots of custom sources and answers of custom registries are revalidated at
  the manager boundary, including `model_construct`-built instances. A malformed
  snapshot fails only its own source and keeps the last good revision; a registry
  answering with another, inactive, unordered or duplicated Skill is refused.
- Every source must have a valid, unique `source_id`.

### AGXAI evidence is mandatory

- Loading, refresh, registration, generation, approval, rejection, removal,
  discovery and bundles each record evidence and a linked decision (identifiers,
  revision, content digest, state; never instructions or reviewer text).
- `xai_runtime` must be `STRICT` or `FAIL_CLOSED` with at least one plugin. The
  default is a strict runtime with the new, bounded and non-durable
  `InMemorySkillEvidence` plugin, closed by the manager.
- New `SkillEvidenceError`: unrecordable evidence refuses the operation before any
  change; an unfinishable run after success reports that the operation was applied.
- Decisions carry the request's tenant and the agent thread and run IDs.

### Storage, decisions and lifecycle

- Filesystem sources resolve documents by Skill ID without a preceding `load()`,
  keep custom filenames on update and delete, refuse Skills defined by several
  files or a default filename holding another Skill, and treat a root that is a
  file as an error.
- PostgreSQL sources enforce `max_document_bytes` in SQL on every read, including
  inside `save` and `delete`; oversized rows are never transferred.
- PostgreSQL `ensure_schema()` refuses, transactionally and with an actionable
  error, to migrate 2.x registry tables holding equivalent active versions.
- An unkeyed approval or rejection retried after a lost response reuses the closed
  feedback event of exactly that Skill revision, content and tenant, so evidence is
  never duplicated.
- `SkillManager` and `RetrievalLoomDiscoveryProvider` share an explicit lifecycle
  (open, closing, closed, failed): concurrent closes share one shutdown, a
  cancelled close never leaves resources half-released, and a failed close can be
  retried without closing released resources twice.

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
