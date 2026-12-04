# Migrating to 3.0

Release 3.0 hardens the API around one rule: **every public operation takes
exactly one typed request object**. There are no aliases or compatibility shims,
so update every call site. The "Before" column shows the 2.x call.

## Manager calls

| Before | 3.0 |
|---|---|
| `SkillManager(config=..., sources=...)` | `SkillManager(SkillManagerSetup(config=..., sources=(...)))` |
| `load(name, version=...)` | `load(LoadSkillRequest(name_or_skill_id=..., version=...))` |
| `discover(query, top_k=..., filters=...)` | `discover(DiscoverSkillsRequest(query=..., top_k=..., filters=SkillDiscoveryFilters(...)))` |
| `register_skill(skill, source_id=...)` | `register_skill(RegisterSkillRequest(skill=..., source_id=...))` |
| `generate_skill(generator, input, ...)` | `generate_skill(GenerateSkillRequest(generator=..., input=..., parent_skill_id=...))` |
| `approve_skill(...)` / `reject_skill(...)` | `approve_skill(ApproveSkillRequest(...))` / `reject_skill(RejectSkillRequest(...))` |
| `build_bundle(skills)` | `build_bundle(BuildBundleRequest(skills=(...)))` |
| `schedule_refresh(interval, ...)` | `schedule_refresh(ScheduleRefreshRequest(interval=..., ...))` |
| `list_skills()` | `list_skills(SkillQuery())` (argument required) |
| `list_pending_skills()` | `list_skills(SkillQuery(states=frozenset({SkillLifecycleState.PENDING_APPROVAL})))` |
| `refresh()` | `refresh(RefreshRequest())` (refresh-engine `RefreshRequest`, required) |
| `remove_skill(skill_id)` | `remove_skill(RemoveSkillRequest(skill_id=...))` |
| `parse_skill_yaml(text)` | `parse_skill_yaml(SkillYamlDocument(content=..., max_bytes=...))` |
| `resolve_dependencies(roots, catalog)` | `resolve_dependencies(ResolveDependenciesRequest(roots=..., catalog=..., max_steps=...))` |
| `model.model_copy(update=...)` | `model.replace(**changes)` (validated) |
| `DefaultSkillValidator()` | Removed; omit `validator` or implement `SkillValidator` |
| `is_skill_id(value)` | Removed; validate through the models |

`manager.setup` and `manager.config` are read-only properties, `source_errors` is a
read-only mapping and `observability_errors` is a `tuple[str, ...]` of
`"event.name: ErrorType"` entries.

## Extension points

| ABC | 3.0 signature |
|---|---|
| `SkillSource` | `load() -> SkillSourceSnapshot(documents=..., errors=...)`, `read(SkillRef)`, conditional `save(SaveSkillDocumentRequest)` and `delete(DeleteSkillDocumentRequest)` (see [custom backends](../guide/storage.md#custom-backends)) |
| `SkillRegistry` | `put(skill)`, `check_put(skill)`, `get(SkillRef)`, `by_name(SkillLookup)`, `all(SkillQuery)` ordered by ID, compare-and-swap `remove(skill)` and `replace_lifecycle(LifecycleTransition(previous=..., current=...))` |
| `DiscoveryProvider` | `index(IndexSkillsRequest(skills=...))`, `discover(DiscoverSkillsRequest)` |
| `FilesystemSkillSource` | `FilesystemSkillSource(FilesystemSkillSourceConfig(root=..., source_id=..., max_document_bytes=..., max_documents=...))` |

New exports: `SkillEvidenceError`, `InMemorySkillEvidence`,
`InMemorySkillEvidenceConfig`, `SkillManagerClosedError`, `SkillRollbackError`, `SkillSourceLimitError`,
`SaveSkillDocumentRequest`, `DeleteSkillDocumentRequest`, `StoredSkillDocument`,
`SourceLimits`, `SourceCapacityCheck`,
`IndexSkillsRequest`, `LifecycleTransition`, `RemoveSkillRequest`, `SkillRef` and
`SkillSourceSnapshot`. Run `SkillSourceContract` / `SkillRegistryContract` from
`skill_manager.testing` against custom backends.

## Behavior changes

- AGXAI evidence is mandatory. `xai_runtime` must use `FailureMode.STRICT` or
  `FAIL_CLOSED` and have at least one plugin; otherwise `SkillManagerSetup`
  raises `ValueError`. Without `xai_runtime`, evidence is kept in memory by
  `InMemorySkillEvidence` (not durable). An operation whose evidence cannot be
  recorded raises `SkillEvidenceError`. See
  [agxai evidence](../integrations/observability.md#agxai-evidence-mandatory).
- `source_errors` of custom sources hide the locator (`document-<hash>`) and the
  reason; snapshots of custom sources and answers of custom registries are
  revalidated, and wrong data raises `SkillSourceError`.
- Filesystem sources find documents by Skill ID; two files with one Skill ID
  block writes to it with `SkillConflictError`, and a root that is a file is an
  error.
- PostgreSQL `ensure_schema()` refuses to migrate 2.x registry tables with
  equivalent active versions (`1.0` and `1.0.0`); resolve them and call it again.
- Pending Skills are persisted to their source, so the review queue survives restarts.
- Approvals are bound to `skill_id`, `revision` and `content_digest`; evidence for
  changed content is rejected and the agent Skill is demoted to `PENDING_APPROVAL`
  on load. With the default in-memory feedback store, agent approvals cannot be
  verified after a restart; configure a persistent store.
- `REJECTED` documents are kept on load only with verified rejection evidence;
  `retain_unverified_rejections=True` keeps those whose event is missing from the
  feedback store.
- `generate_skill(parent_skill_id=...)` requires a `REJECTED` parent; the result
  gets a new `skill_id`, `revision = parent.revision + 1` and is never auto-approved.
- Failed mutations compensate; if compensation fails, `SkillRollbackError` (an
  `ExceptionGroup`, `exceptions[0]` = original error) is raised.
- Cancelled mutations run to completion before `CancelledError` is re-raised.
- Concurrent writers get `SkillConflictError` instead of overwriting newer work;
  writes beyond a source limit raise `SkillSourceLimitError`.
- Messages of errors raised by custom components are withheld from callers,
  including from `__cause__`, `__context__` and formatted tracebacks; log inside
  the component to diagnose it.
- After `aclose()` every operation raises `SkillManagerClosedError`; `aclose()` is
  idempotent, aggregates sanitized cleanup failures in an `ExceptionGroup` and
  retries only the resources that failed when called again. The manager
  now also closes its default discovery provider and registry.
- Discovery provider output is re-validated (only `ACTIVE` catalog Skills,
  deduplicated, capped to `top_k`).
- Capability resolution runs concurrently, bounded by
  `SkillManagerConfig.capability_concurrency` (default 8); the router's ranking is
  preserved (the first ranked match wins).
- New config fields: `capability_concurrency`, `dependency_max_steps` and
  `error_history_size`.
- YAML parsing is strict (duplicate keys rejected); filesystem sources reject
  symlinks, enforce per-document and document-count limits and write atomically.
- Skill IDs are `sk_` plus a real ULID.
- Models are deeply immutable; mappings are read-only `FrozenDict` values.
- Credential-like keys (`api_key`, `token`, `password`, `authorization`,
  `secret`, ...) are rejected at any depth in request metadata, generation context
  and prompts.
- The OpenTelemetry sink no longer exposes its provider attributes; `aclose()` is idempotent.
- The deepagents example and optional dependency were removed.

```python
# Before
pending = await manager.list_pending_skills()
await manager.refresh()
await manager.remove_skill(skill.skill_id)

# 3.0
from refresh_engine import RefreshRequest
from skill_manager import RemoveSkillRequest, SkillLifecycleState, SkillQuery

pending = await manager.list_skills(
    SkillQuery(states=frozenset({SkillLifecycleState.PENDING_APPROVAL}))
)
await manager.refresh(RefreshRequest())
await manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
```
