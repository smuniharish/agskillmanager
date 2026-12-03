# Extension contracts

Sources expose a validated `source_id` and return a `SkillSourceSnapshot` from
`load()`: `documents` maps stable locators to YAML text and `errors` maps the
locators of unreadable documents to sanitized messages. Report per-document
failures in `errors` instead of failing the whole load, so the manager keeps the
last good revision of those Skills. `save(skill)` stores one document per Skill ID
and replaces it atomically and idempotently; `delete(SkillRef)` ignores unknown
IDs. Apply `SkillSourceContract` to each backend.

The manager writes the source first and then the registry. If the registry write
fails it restores or deletes the source document; if that compensation also fails
it raises `SkillRollbackError`. Sources are not compare-and-swap, so concurrent
cross-process writes of the same Skill ID can make a source diverge until the next
refresh.

Registries must enforce immutable content, reject stale writes, permit idempotent
rewrites, maintain one active revision per name/version, expose a side-effect-free
`check_put`, and implement `remove(skill)` and
`replace_lifecycle(LifecycleTransition)` as compare-and-swap operations. `get`
receives a `SkillRef`, `by_name` a `SkillLookup` and `all` a `SkillQuery` (use
`query.matches(skill)` and return results ordered by Skill ID). Apply
`SkillRegistryContract` to each backend.

Generators return Skill data and accept SkillGenerationRequest, including parent
and rejection history. Validators return a Skill or raise SkillValidationError.
Discovery providers receive `IndexSkillsRequest` and `DiscoverSkillsRequest` and
return at most `request.top_k` Skills for which `request.matches(skill)` holds,
never invented or duplicated Skills, and release owned resources in `aclose`. The
manager revalidates every result. RetrievalLoom embedding models must return
vectors of their declared `dimensions`; rerankers score only the items they
receive. Sinks receive sanitized events.

Use explicit ownership and backend-specific chained exceptions. Database adapters
must preserve atomicity and concurrent-write guarantees, not merely pass sequential tests.
