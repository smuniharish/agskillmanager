# Sources and storage

Sources store YAML; registries index validated revisions. They are separate ABCs.

```python
from pathlib import Path

from skill_manager import (
    FilesystemSkillSource,
    FilesystemSkillSourceConfig,
    SkillManager,
    SkillManagerSetup,
)


async def open_catalog():
    source = FilesystemSkillSource(
        FilesystemSkillSourceConfig(root=Path("skills"), source_id="team")
    )
    async with SkillManager(SkillManagerSetup(sources=(source,))) as manager:
        return await manager.list_skills()
```

The first source is the default write target. Set `source_id=` on
`RegisterSkillRequest` or `GenerateSkillRequest` to write into a specific source.
Source IDs must be unique; keep ownership of individual
Skill IDs unambiguous across sources.

Filesystem sources read `.yaml` and `.yml`, refuse symlinks and path escapes,
and atomically replace files. Loaded filenames are preserved. Malformed documents
appear in `source_errors`; healthy entries remain available. During refresh,
malformed replacements retain the last valid revision.

## PostgreSQL

Install `agskillmanager[postgres]`. Pass an open psycopg `AsyncConnectionPool` to
`PostgresSkillRegistry(PostgresSkillRegistryConfig(pool=pool, table=...))` and/or
`PostgresSkillSource(PostgresSkillSourceConfig(pool=pool, source_id=..., table=...))`;
call `ensure_schema()` once.
Tables use validated identifiers and bound parameters. Transactions and a partial
unique index enforce one active revision per name/version across processes.
Index names are deterministic and bounded independently of the table name,
including PostgreSQL's full 63-character table-name limit.

Pools stay caller-owned unless `owns_pool=True`. On Windows use
`asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)` for psycopg.
See the [PostgreSQL example](../examples/index.md#service-backed-examples).

## Custom backends

Subclass `SkillSource` or `SkillRegistry`, implement every abstract async method
(`SkillRegistry.by_name` receives a `SkillLookup` and `all` an optional `SkillQuery`),
then run the shipped `SkillSourceContract` or `SkillRegistryContract`.
See [extension APIs](../api/extensions.md) and [Agent Skills](../agent-skills/index.md).
