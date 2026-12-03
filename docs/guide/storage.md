# Sources and storage

Sources store YAML; registries index validated revisions. They are separate ABCs.

```python
from pathlib import Path

from skill_manager import (
    FilesystemSkillSource,
    FilesystemSkillSourceConfig,
    SkillManager,
    SkillManagerSetup,
    SkillQuery,
)


async def open_catalog():
    source = FilesystemSkillSource(
        FilesystemSkillSourceConfig(
            root=Path("skills"), source_id="team", max_document_bytes=250_000, max_documents=5_000
        )
    )
    async with SkillManager(SkillManagerSetup(sources=(source,))) as manager:
        return await manager.list_skills(SkillQuery())
```

The first source is the default write target. Set `source_id=` on
`RegisterSkillRequest` or `GenerateSkillRequest` to write into a specific source.
Source IDs must be unique and match `[A-Za-z0-9][A-Za-z0-9._:-]{0,127}`; keep
ownership of individual Skill IDs unambiguous across sources. Pending revisions
are stored in their source too. `remove_skill(RemoveSkillRequest(skill_id=...))`
deletes the document and the registry entry.

## Loading

`SkillSource.load()` returns a `SkillSourceSnapshot`: `documents` maps stable
locators to YAML text and `errors` maps the locators of unreadable documents to
messages. Each document is parsed with a strict YAML loader (duplicate keys are
rejected at any depth, as are credential-like keys), validated and governed.
Unreadable or invalid documents keep their last good revision and are reported in
`manager.source_errors` (a read-only mapping keyed `"source_id:locator"`); healthy
documents remain available. `REJECTED` documents are always kept.

## Filesystem limits

`FilesystemSkillSource` reads `*.yaml` and `*.yml` files in its root and:

- Rejects symbolic links, non-regular files and path escapes.
- Reports files larger than `max_document_bytes` (default 1,000,000) as errors.
- Fails the whole load when the directory holds more than `max_documents`
  (default 100,000) documents.
- Reports two documents declaring the same `skill_id` as an error.
- Writes atomically (temporary file, `fsync`, rename) and preserves loaded filenames.

## Write and compensation flow

Registration and generation run under the manager's mutation lock and write the
source before the registry:

```mermaid
flowchart TD
    start["register / generate"] --> check["registry.check_put (no write)"]
    check -->|conflict| fail["raise; nothing written"]
    check --> save["source.save"]
    save -->|fails| fail
    save --> put["registry.put"]
    put -->|ok| index["mark discovery index stale"]
    put -->|fails| undo["restore previous document or delete new one"]
    undo -->|ok| raise["re-raise original error"]
    undo -->|fails| rollback["raise SkillRollbackError (exceptions[0] = original error)"]
```

Lifecycle transitions (approve, reject) and removals work the other way round:
they compare-and-swap the registry first, then update or delete the source
document, and undo the registry change if the source write fails. Without a
source, only the registry is written.

`SkillRollbackError` is an `ExceptionGroup`: the first exception is the original
failure and the rest are compensation failures. The source and registry may then
disagree; fix the backend and call `refresh(RefreshRequest())` to resynchronize.

## Concurrency across processes

One manager serializes writes in-process. Registries use compare-and-swap
(`remove(skill)` and `replace_lifecycle(LifecycleTransition(previous=..., current=...))`),
and the PostgreSQL registry enforces one active revision per name/version across
processes. Sources are written first and are not compare-and-swap, so concurrent
cross-process writes of the same `skill_id` can leave a source document that
differs from the registry until the next refresh. Route writes for one Skill
through one process when that matters.

## PostgreSQL

Install `agskillmanager[postgres]`. Pass an open psycopg `AsyncConnectionPool` to
`PostgresSkillRegistry(PostgresSkillRegistryConfig(pool=pool, table=...))` and/or
`PostgresSkillSource(PostgresSkillSourceConfig(pool=pool, source_id=..., table=..., max_document_bytes=..., max_documents=...))`;
call `ensure_schema()` once.
Tables use validated identifiers and bound parameters. Transactions and a partial
unique index enforce one active revision per name/version across processes.
Index names are deterministic and bounded independently of the table name,
including PostgreSQL's full 63-character table-name limit.

Pools stay caller-owned unless `owns_pool=True`. On Windows use
`asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)` for psycopg.
See the [PostgreSQL example](../examples/index.md#service-backed-examples).

## Custom backends

Subclass `SkillSource` (`source_id`, `load() -> SkillSourceSnapshot`,
`save(skill)`, `delete(SkillRef)`) or `SkillRegistry` (`put`, `check_put`,
`get(SkillRef)`, `by_name(SkillLookup)`, `all(SkillQuery)` ordered by Skill ID,
compare-and-swap `remove(skill)` and `replace_lifecycle(LifecycleTransition)`),
then subclass the shipped `SkillSourceContract` or `SkillRegistryContract` from
`skill_manager.testing` in your test suite.
See [extension APIs](../api/extensions.md) and [Agent Skills](../agent-skills/index.md).
