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
documents remain available. A loaded `REJECTED` document is kept only when its
rejection event verifies in the feedback store; with a missing or unreadable event
it is excluded unless `SkillManagerConfig.retain_unverified_rejections=True`
(see [governance](governance.md)).

## Source limits

Every source enforces two limits, before writing as well as while loading, so a
document that was saved can always be loaded again:

- `max_document_bytes` (default 1,000,000): the UTF-8 size of one document. A
  larger document is refused with `SkillSourceLimitError` and nothing is written;
  on load it is reported in `source_errors`.
- `max_documents` (default 100,000): a new Skill beyond the limit is refused with
  `SkillSourceLimitError`. Rewriting an existing document is always allowed, also
  when the source is full. The count is taken under the source's write lock, so
  concurrent registrations, in any process, never exceed it.

`SkillManagerConfig.max_document_bytes` additionally bounds every document the
manager writes or parses. A refused write changes neither the source nor the
registry.

## Filesystem source

`FilesystemSkillSource` reads `*.yaml` and `*.yml` files in its root and:

- Opens files without following symbolic links and rejects links, non-regular
  files and path escapes. It checks that the opened file is the one that was
  listed (inode, size and modification time), so a swap between listing and
  reading is reported instead of read.
- Reports invalid UTF-8 and two documents declaring the same `skill_id` as errors.
- Fails the whole load when the directory holds more than `max_documents` documents.
- Writes to a temporary file in the same directory, flushes it to disk, renames it
  atomically over the target and syncs the directory, so a document is never torn.
- Finds a Skill's document by its `skill_id`, not its filename, also in a fresh
  source that has not loaded yet. Every read, save and delete considers every
  document under the directory lock (files unchanged since they were last parsed
  are not read again), so a second file declaring the Skill is detected however
  the first was found. Custom filenames are preserved on update and delete; new
  Skills are written to `<skill_id>.yaml`. If several files declare the
  `skill_id`, or `<skill_id>.yaml` holds another Skill, reads and writes raise
  `SkillConflictError` and nothing is written or deleted; remove the extra file
  and retry. A file that cannot be read fails the operation if it may hold the
  Skill (`<skill_id>.yaml`, or a file last seen declaring it), so an unreadable
  copy never hides a conflict.
- A missing root is an empty source (created on the first write); a root that
  exists but is not a directory is a configuration error (`SkillSourceError`).
- Holds an exclusive lock on `<root>/.agskillmanager.lock` (`filelock`) for every
  load, read and write; `lock_timeout` (default 30 s) bounds the wait.

## Write and compensation flow

The source and the registry are independent stores, so a mutation is a
*compensated* sequence of conditional writes, not an atomic transaction.
Registration, generation and removal write the source document first; approval
and rejection compare-and-swap the registry first:

```mermaid
flowchart TD
    start["register / generate / remove"] --> check["registry.check_put (register and generate; no write)"]
    check -->|conflict| fail["raise; nothing written"]
    check --> read["read the current document; it must be the one this manager knows"]
    read -->|changed elsewhere| conflict["SkillConflictError; call refresh"]
    read --> save["source.save / delete, conditional on that exact document"]
    save -->|refused: conflict or limit| fail
    save -->|fails| restore
    save --> put["registry.put / remove (compare-and-swap)"]
    put -->|ok| done["commit; mark discovery index stale"]
    put -->|fails, but was applied| done
    put -->|fails| restore["restore the exact previous document (conditional, idempotent)"]
    restore -->|ok| raise["re-raise the original error"]
    restore -->|fails| rollback["SkillRollbackError (exceptions[0] = original error)"]
```

- Before writing, the manager reads the stored document under the source's lock.
  It replaces it only if it is the document this manager last read or wrote, or
  the serialization of the registry's revision (written by another manager sharing
  the registry). Otherwise it raises `SkillConflictError`; `refresh(RefreshRequest())`
  reloads the source.
- A source write that raises leaves the document either unchanged or exactly the
  requested result (for example when the directory sync fails after the rename).
  The manager does not guess: it restores the exact previous document with
  another conditional write, which is a no-op if the first write never happened.
- When a registry write raises, the manager reads the registry back. If the write
  was applied after all, the mutation is completed instead of undone; if the
  outcome cannot be read, it raises `SkillRollbackError`.
- Approvals and rejections compare-and-swap the lifecycle in the registry, then
  write the document, and swap the lifecycle back if the document write fails.

`SkillRollbackError` is an `ExceptionGroup`: the first exception is the original
failure and the rest are compensation failures. Only then may the source and
registry disagree; fix the backend and call `refresh(RefreshRequest())`.

## Concurrency across processes

Several managers, in one or many processes, can share sources and a registry:

| Layer | Guarantee |
|---|---|
| Manager | One mutation lock serializes the manager's own writes. It is process-local. |
| Filesystem source | Writes are conditional on the expected document, under an exclusive `filelock` on the directory shared by every process (and hosts whose shared filesystem supports `flock`/`LockFileEx`). |
| PostgreSQL source | Writes are conditional on the expected document inside a transaction holding a per-source advisory lock; the document limit is checked under the same lock. |
| Registries | `put`, `remove(skill)` and `replace_lifecycle(LifecycleTransition(previous=..., current=...))` are compare-and-swap; PostgreSQL enforces one active revision per name/version. |

A stale manager therefore gets `SkillConflictError` instead of overwriting newer
work, and two managers creating the same Skill produce one winner. Locks are
never nested: the manager's lock is taken first, then one store lock per call, so
managers cannot deadlock each other. Programs that edit a source directory
without the lock are not coordinated; their edits are detected as conflicts when
a manager is about to replace the document.

## PostgreSQL

Install `agskillmanager[postgres]`. Pass an open psycopg `AsyncConnectionPool` to
`PostgresSkillRegistry(PostgresSkillRegistryConfig(pool=pool, table=...))` and/or
`PostgresSkillSource(PostgresSkillSourceConfig(pool=pool, source_id=..., table=..., max_document_bytes=..., max_documents=...))`;
call `ensure_schema()` once.
Tables use validated identifiers and bound parameters.

The source checks `octet_length(document)` in SQL before selecting a document, on
load, `read` and the reads inside `save`/`delete`, so an oversized row is never
transferred. On load it is reported in `source_errors`; `read`, `save` and
`delete` raise `SkillSourceLimitError` without changing anything. Repair or
remove such a row in the database, or raise `max_document_bytes`.

### Schema migration

`ensure_schema()` is idempotent and runs in one transaction. Registry tables
created by 2.x keyed versions by their exact text; they are migrated to canonical
PEP 440 keys (`1.0` and `1.0.0` are the same version). Before the unique index is
created, the migration looks for active revisions that would collide. If any
exist, it raises `SkillConflictError` naming each `skill_id (version)` group (no
document contents) and rolls back, leaving the table unchanged. Nothing is
deleted or merged automatically: keep one revision per group active (for example
reject or remove the others), then call `ensure_schema()` again. Transactions and a partial
unique index enforce one active revision per name/version across processes.
Index names are deterministic and bounded independently of the table name,
including PostgreSQL's full 63-character table-name limit.

Pools stay caller-owned unless `owns_pool=True`. On Windows use
`asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)` for psycopg.
See the [PostgreSQL example](../examples/index.md#service-backed-examples).

## Custom backends

Subclass `SkillSource` (`source_id`, `load() -> SkillSourceSnapshot`,
`read(SkillRef)`, conditional `save(SaveSkillDocumentRequest)` and
`delete(DeleteSkillDocumentRequest)`) or `SkillRegistry` (`put`, `check_put`,
`get(SkillRef)`, `by_name(SkillLookup)`, `all(SkillQuery)` ordered by Skill ID,
compare-and-swap `remove(skill)` and `replace_lifecycle(LifecycleTransition)`).
Inside your source's lock, read the stored document and call
`request.plan(StoredSkillDocument(content=stored))`: it returns whether to write
and raises `SkillConflictError` when the document is not the expected one. Use
`SourceLimits.check_size(request)` and
`SourceLimits.check_capacity(SourceCapacityCheck(skill_id=..., stored_documents=...))`
before a new document is written. Then subclass the shipped `SkillSourceContract`
or `SkillRegistryContract` from `skill_manager.testing` in your test suite.
See [extension APIs](../api/extensions.md) and [Agent Skills](../agent-skills/index.md).
