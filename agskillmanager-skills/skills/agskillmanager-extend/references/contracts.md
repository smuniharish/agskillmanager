# Extension contracts

Sources expose a validated `source_id` and return a `SkillSourceSnapshot` from
`load()`: `documents` maps stable locators to YAML text and `errors` maps the
locators of unreadable documents to sanitized messages. Report per-document
failures in `errors` instead of failing the whole load, so the manager keeps the
last good revision of those Skills. `read(SkillRef)` returns one stored document
from storage, not a cache.

`save(SaveSkillDocumentRequest)` and `delete(DeleteSkillDocumentRequest)` are
conditional. Under a lock or transaction shared by every writer, including other
processes, read the stored document and call
`request.plan(StoredSkillDocument(content=stored))`: it returns False when the
request is already applied (a no-op retry), raises `SkillConflictError` when the
stored document is not `request.expected`, and returns True when the write must
happen. Before adding a document, call `SourceLimits.check_size(request)` and
`check_capacity(SourceCapacityCheck(...))` with the count read under the same
lock; rewriting an existing document is allowed when the source is full. A write
that raises must leave the document unchanged or exactly the requested result.
Apply `SkillSourceContract` (its `make_source(limits)` receives `SourceLimits`) to
each backend.

The manager registers and removes by writing the source and then the registry, and
decides by compare-and-swapping the registry and then writing the source. A failure
restores the exact previous state; if that compensation also fails it raises
`SkillRollbackError`. Error messages of custom components are withheld from callers.

Registries must enforce immutable content, reject stale writes, permit idempotent
rewrites, maintain one active revision per name/version, expose a side-effect-free
`check_put`, and implement `remove(skill)` and
`replace_lifecycle(LifecycleTransition)` as compare-and-swap operations. `get`
receives a `SkillRef`, `by_name` a `SkillLookup` and `all` a `SkillQuery` (use
`query.matches(skill)` and return results ordered by Skill ID). Apply
`SkillRegistryContract` to each backend.

Generators return Skill data and accept `SkillGenerationRequest`: `input`, `parent`,
its rejections (newest first, scoped to the tenant of `execution_context`) and
the `execution_context` itself. Validators return a Skill or raise SkillValidationError.
Discovery providers receive `IndexSkillsRequest` and `DiscoverSkillsRequest` and
return at most `request.top_k` Skills for which `request.matches(skill)` holds,
never invented or duplicated Skills, and release owned resources in `aclose`. The
manager revalidates every result. RetrievalLoom embedding models must return
vectors of their declared `dimensions`; rerankers score only the items they
receive. Sinks receive sanitized events. Source snapshots and registry answers are
revalidated by the manager (also `model_construct`-built ones); a registry must
answer exactly the requested Skill, ID-ordered and without duplicates. Never put
secrets in locators or error text: they are withheld from `source_errors` anyway.

Use explicit ownership and backend-specific chained exceptions. The manager
withholds the messages of a custom component's errors and of their whole
`__cause__`/`__context__` chain from callers, so log diagnostics inside the adapter.
Database adapters
must preserve atomicity and concurrent-write guarantees, not merely pass sequential tests.
