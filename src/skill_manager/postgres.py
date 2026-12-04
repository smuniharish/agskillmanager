"""PostgreSQL Skill source and registry.

Install with ``pip install 'agskillmanager[postgres]'``. Both classes take one
config object holding a psycopg ``AsyncConnectionPool``; the caller opens it,
and the class closes it in ``aclose`` only when configured with
``owns_pool=True``. Call `ensure_schema` once per table to create or upgrade
the table and its indexes; concurrent calls are serialized by an advisory lock.
On Windows, run psycopg's async API on a selector event loop:
``asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)``.
"""

from __future__ import annotations

import re
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from skill_manager._optional import optional_import
from skill_manager._redaction import public
from skill_manager._types import SourceId, version_key
from skill_manager.errors import (
    SkillConflictError,
    SkillNotFoundError,
    SkillSourceError,
    SkillSourceLimitError,
)
from skill_manager.models import Skill, SkillLifecycleState
from skill_manager.registry import SkillRegistry, _check_write, _latest
from skill_manager.sources import (
    DEFAULT_MAX_DOCUMENT_BYTES,
    DEFAULT_MAX_DOCUMENTS,
    DeleteSkillDocumentRequest,
    SaveSkillDocumentRequest,
    SkillSource,
    SkillSourceSnapshot,
    SourceCapacityCheck,
    SourceLimits,
    StoredSkillDocument,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    from skill_manager.requests import LifecycleTransition, SkillLookup, SkillQuery, SkillRef

_psycopg = optional_import("psycopg", "postgres")
_sql = optional_import("psycopg.sql", "postgres")
_Jsonb = optional_import("psycopg.types.json", "postgres").Jsonb
_TABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
_ACTIVE = SkillLifecycleState.ACTIVE.value
# Colliding groups named in a failed migration's error.
_COLLISIONS_SHOWN = 10


def _check_table(name: str) -> str:
    if not _TABLE.fullmatch(name):
        raise ValueError("table must be a plain SQL identifier of at most 63 characters")
    return name


_TableName = Annotated[str, AfterValidator(_check_table)]


class _PoolConfig(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", arbitrary_types_allowed=True, hide_input_in_errors=True
    )

    pool: Any
    owns_pool: bool = False


class PostgresSkillSourceConfig(_PoolConfig):
    """The single input of `PostgresSkillSource`.

    Attributes:
        pool: Open psycopg ``AsyncConnectionPool``.
        source_id: Stable identifier for this source.
        table: Plain SQL table name; created by `ensure_schema`.
        owns_pool: Close ``pool`` in `aclose`.
        max_document_bytes: Largest document read or written; larger stored
            ones are reported as errors without being transferred.
        max_documents: Most documents this source may hold.
    """

    source_id: SourceId = "postgres"
    table: _TableName = "skill_manager_documents"
    max_document_bytes: int = Field(default=DEFAULT_MAX_DOCUMENT_BYTES, ge=1)
    max_documents: int = Field(default=DEFAULT_MAX_DOCUMENTS, ge=1)


class PostgresSkillRegistryConfig(_PoolConfig):
    """The single input of `PostgresSkillRegistry`.

    Attributes:
        pool: Open psycopg ``AsyncConnectionPool``.
        table: Plain SQL table name; created by `ensure_schema`.
        owns_pool: Close ``pool`` in `aclose`.
    """

    table: _TableName = "skill_manager_skills"


@asynccontextmanager
async def _borrow(
    pool: AsyncConnectionPool[Any],
    message: str,
    conflict: str = "a concurrent write created the same document",
) -> AsyncGenerator[AsyncConnection[Any]]:
    """Borrow a pooled connection, translating database errors into Skill errors.

    Messages name only the operation and the database error class, never the
    connection string or the server's message.
    """
    try:
        async with pool.connection() as connection:
            yield connection
    except _psycopg.errors.UniqueViolation:
        raise SkillConflictError(conflict) from None
    except _psycopg.Error as error:
        raise SkillSourceError(f"{message}: {type(error).__name__}") from None


class _PoolOwner:
    def __init__(self, config: _PoolConfig) -> None:
        self._pool: AsyncConnectionPool[Any] = config.pool
        self._owns_pool = config.owns_pool

    @public
    async def aclose(self) -> None:
        """Close the pool when this object owns it; closing again does nothing."""
        if self._owns_pool and not self._pool.closed:
            await self._pool.close()


async def _schema_lock(connection: AsyncConnection[Any], table: str) -> None:
    await connection.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))", ("skill_manager:" + table,)
    )


class PostgresSkillSource(_PoolOwner, SkillSource):
    """Store Skill YAML documents in one PostgreSQL table, keyed by source and Skill ID.

    Several sources can share a table under different ``source_id`` values.
    Every save and delete runs in one transaction holding a per-source
    advisory lock: the stored document is compared with the expected one, the
    document count is checked before an insert, and the change commits
    all-or-nothing. Writers in any process therefore never overwrite a
    document they did not read, and never exceed ``max_documents``. Size
    limits are checked before the transaction starts, and no query transfers
    a stored document larger than ``max_document_bytes``: such a record is
    reported by `load` and `read`, and `save` and `delete` refuse it with
    `SkillSourceLimitError` without changing it, so an operator must repair
    or remove it in the database.

    Args:
        config: The pool, source identifier, table and limits.
    """

    def __init__(self, config: PostgresSkillSourceConfig) -> None:
        super().__init__(config)
        self._source_id = config.source_id
        self._table_name = config.table
        self._table = _sql.Identifier(config.table)
        self._limits = SourceLimits(
            max_documents=config.max_documents, max_document_bytes=config.max_document_bytes
        )

    @property
    def source_id(self) -> str:
        """Return the configured source identifier."""
        return self._source_id

    @public
    async def ensure_schema(self) -> None:
        """Create the document table if it does not exist."""
        async with (
            _borrow(self._pool, "cannot create the Skill document table") as connection,
            connection.transaction(),
        ):
            await _schema_lock(connection, self._table_name)
            await connection.execute(
                self._sql(
                    "CREATE TABLE IF NOT EXISTS {table} ("
                    " source_id text NOT NULL,"
                    " skill_id text NOT NULL,"
                    " document text NOT NULL,"
                    " updated_at timestamptz NOT NULL DEFAULT now(),"
                    " PRIMARY KEY (source_id, skill_id))"
                )
            )

    @public
    async def load(self) -> SkillSourceSnapshot:
        """Return every document of this source, keyed by Skill ID."""
        rows = await self._execute(
            "SELECT skill_id, CASE WHEN octet_length(document) <= %s THEN document END"
            " FROM {table} WHERE source_id = %s ORDER BY skill_id LIMIT %s",
            (self._limits.max_document_bytes, self._source_id, self._limits.max_documents + 1),
            f"cannot load PostgreSQL Skill source {self._source_id!r}",
            fetch=True,
        )
        if len(rows) > self._limits.max_documents:
            raise SkillSourceError(
                f"Skill source {self._source_id!r} holds more than"
                f" {self._limits.max_documents} documents"
            )
        too_large = f"exceeds the {self._limits.max_document_bytes}-byte document limit"
        return SkillSourceSnapshot(
            documents={key: document for key, document in rows if document is not None},
            errors={key: too_large for key, document in rows if document is None},
        )

    @public
    async def read(self, ref: SkillRef) -> str | None:
        """Return the document of ``ref.skill_id``, or None if there is none."""
        rows = await self._execute(
            "SELECT CASE WHEN octet_length(document) <= %s THEN document END"
            " FROM {table} WHERE source_id = %s AND skill_id = %s",
            (self._limits.max_document_bytes, self._source_id, ref.skill_id),
            f"cannot read Skill {ref.skill_id!r}",
            fetch=True,
        )
        if not rows:
            return None
        if rows[0][0] is None:
            raise SkillSourceLimitError(
                f"Skill {ref.skill_id!r} exceeds the"
                f" {self._limits.max_document_bytes}-byte document limit"
            )
        return rows[0][0]

    @public
    async def save(self, request: SaveSkillDocumentRequest) -> None:
        """Insert or replace the document in one transaction if the stored one is expected."""
        self._limits.check_size(request)
        async with self._locked(f"cannot persist Skill {request.skill_id!r}") as connection:
            current = await self._current(connection, request.skill_id)
            if not request.plan(StoredSkillDocument(content=current)):
                return
            if current is None:
                cursor = await connection.execute(
                    self._sql("SELECT count(*) FROM {table} WHERE source_id = %s"),
                    (self._source_id,),
                )
                (stored,) = await cursor.fetchone() or (0,)
                self._limits.check_capacity(
                    SourceCapacityCheck(skill_id=request.skill_id, stored_documents=stored)
                )
                query = "INSERT INTO {table} (document, source_id, skill_id) VALUES (%s, %s, %s)"
            else:
                query = (
                    "UPDATE {table} SET document = %s, updated_at = now()"
                    " WHERE source_id = %s AND skill_id = %s"
                )
            await connection.execute(
                self._sql(query), (request.document, self._source_id, request.skill_id)
            )

    @public
    async def delete(self, request: DeleteSkillDocumentRequest) -> None:
        """Delete the document in one transaction if it is the expected one."""
        async with self._locked(f"cannot delete Skill {request.skill_id!r}") as connection:
            current = await self._current(connection, request.skill_id)
            if request.plan(StoredSkillDocument(content=current)):
                await connection.execute(
                    self._sql("DELETE FROM {table} WHERE source_id = %s AND skill_id = %s"),
                    (self._source_id, request.skill_id),
                )

    @asynccontextmanager
    async def _locked(self, message: str) -> AsyncGenerator[AsyncConnection[Any]]:
        """Open a transaction holding this source's advisory lock.

        Every writer of the source takes the same lock first, so writes and
        the document count checked before an insert are serialized across
        processes; the lock is released when the transaction ends.
        """
        async with _borrow(self._pool, message) as connection, connection.transaction():
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (f"skill_manager:source:{self._table_name}:{self._source_id}",),
            )
            yield connection

    async def _current(self, connection: AsyncConnection[Any], skill_id: str) -> str | None:
        """Return the stored document, never transferring one above the size limit."""
        cursor = await connection.execute(
            self._sql(
                "SELECT CASE WHEN octet_length(document) <= %s THEN document END"
                " FROM {table} WHERE source_id = %s AND skill_id = %s"
            ),
            (self._limits.max_document_bytes, self._source_id, skill_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        if row[0] is None:
            raise SkillSourceLimitError(
                f"the stored document of Skill {skill_id!r} exceeds the"
                f" {self._limits.max_document_bytes}-byte document limit;"
                " repair or remove it in the database"
            )
        return row[0]

    async def _execute(
        self, query: str, params: tuple[Any, ...], message: str, *, fetch: bool = False
    ) -> list[Any]:
        async with _borrow(self._pool, message) as connection:
            cursor = await connection.execute(self._sql(query), params)
            return await cursor.fetchall() if fetch else []

    def _sql(self, query: str) -> Any:
        return _sql.SQL(query).format(table=self._table)


class PostgresSkillRegistry(_PoolOwner, SkillRegistry):
    """Shared Skill catalog in PostgreSQL, safe across processes.

    Every write is a database-side compare-and-swap: an upsert only replaces a
    lower revision or an identical document, and lifecycle changes and
    removals only apply to the exact stored document the caller decided
    against. A partial unique index on name and canonical version guarantees
    one ``ACTIVE`` revision per Skill version. A lost race raises
    `SkillConflictError`.

    Args:
        config: The pool and table.
    """

    def __init__(self, config: PostgresSkillRegistryConfig) -> None:
        super().__init__(config)
        self._table_name = config.table
        self._table = _sql.Identifier(config.table)
        digest = sha256(config.table.encode("ascii")).hexdigest()[:32]
        self._active_index = _sql.Identifier(f"sm_active_v2_{digest}")
        self._legacy_index = _sql.Identifier(f"sm_active_{digest}")

    @public
    async def ensure_schema(self) -> None:
        """Create the catalog table and its indexes, upgrading a 2.x table in place.

        A 2.x table gains the ``version_key`` column, filled from each row's
        version, and its exact-version active index is replaced by one on the
        canonical version. The upgrade runs in one transaction under an
        advisory lock, so a failure leaves the table as it was.

        Raises:
            SkillConflictError: If ``ACTIVE`` rows share a name and a canonical
                version, such as ``1.0`` and ``1.0.0``. Nothing is changed and
                no row is deleted: keep one of them ``ACTIVE`` (remove or
                reject the others), then call `ensure_schema` again.
        """
        async with self._connection() as connection, connection.transaction():
            await _schema_lock(connection, self._table_name)
            await connection.execute(
                self._sql(
                    "CREATE TABLE IF NOT EXISTS {table} ("
                    " skill_id text PRIMARY KEY,"
                    " name text NOT NULL,"
                    " version text NOT NULL,"
                    " version_key text,"
                    " revision integer NOT NULL,"
                    " state text NOT NULL,"
                    " document jsonb NOT NULL)"
                )
            )
            await connection.execute(
                self._sql("ALTER TABLE {table} ADD COLUMN IF NOT EXISTS version_key text")
            )
            cursor = await connection.execute(
                self._sql("SELECT skill_id, version FROM {table} WHERE version_key IS NULL")
            )
            backfill = [
                (version_key(version), skill_id) for skill_id, version in await cursor.fetchall()
            ]
            if backfill:
                async with connection.cursor() as update:
                    await update.executemany(
                        self._sql("UPDATE {table} SET version_key = %s WHERE skill_id = %s"),
                        backfill,
                    )
            await self._refuse_collisions(connection)
            for statement in (
                "ALTER TABLE {table} ALTER COLUMN version_key SET NOT NULL",
                "CREATE UNIQUE INDEX IF NOT EXISTS {active} ON {table} (name, version_key)"
                " WHERE state = 'ACTIVE'",
                "DROP INDEX IF EXISTS {legacy}",
            ):
                await connection.execute(self._sql(statement))

    async def _refuse_collisions(self, connection: AsyncConnection[Any]) -> None:
        """Raise before the canonical-version index is built over ambiguous active rows."""
        cursor = await connection.execute(
            self._sql(
                "SELECT name, version_key,"
                " array_agg(skill_id || ' (' || version || ')' ORDER BY skill_id),"
                " count(*) OVER ()"
                " FROM {table} WHERE state = 'ACTIVE' GROUP BY name, version_key"
                " HAVING count(*) > 1 ORDER BY name, version_key LIMIT %s"
            ),
            (_COLLISIONS_SHOWN,),
        )
        rows = await cursor.fetchall()
        if not rows:
            return
        groups = "; ".join(
            f"{name!r} {key!r}: {', '.join(skills)}" for name, key, skills, _ in rows
        )
        raise SkillConflictError(
            f"cannot upgrade {self._table_name!r}: {rows[0][3]} groups of ACTIVE Skills share"
            f" a name and canonical version ({groups}); keep one ACTIVE revision per group,"
            " remove or reject the others, and call ensure_schema again"
        )

    @public
    async def put(self, skill: Skill) -> None:
        """Insert, upgrade or idempotently rewrite one Skill."""
        async with self._connection() as connection, connection.transaction():
            await self._check(connection, skill, lock=True)
            cursor = await connection.execute(
                self._sql(
                    "INSERT INTO {table}"
                    " (skill_id, name, version, version_key, revision, state, document)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (skill_id) DO UPDATE SET"
                    " revision = EXCLUDED.revision, state = EXCLUDED.state,"
                    " document = EXCLUDED.document"
                    " WHERE {table}.name = EXCLUDED.name AND {table}.version = EXCLUDED.version"
                    " AND ({table}.revision < EXCLUDED.revision"
                    " OR {table}.document = EXCLUDED.document)"
                    " RETURNING 1"
                ),
                (
                    skill.skill_id,
                    skill.metadata.name,
                    skill.metadata.version,
                    version_key(skill.metadata.version),
                    skill.revision,
                    skill.lifecycle.state.value,
                    _document(skill),
                ),
            )
            if await cursor.fetchone() is None:
                raise SkillConflictError(f"Skill {skill.skill_id!r} changed concurrently")

    @public
    async def check_put(self, skill: Skill) -> None:
        """Validate a write without applying it."""
        async with self._connection() as connection:
            await self._check(connection, skill, lock=False)

    @public
    async def get(self, ref: SkillRef) -> Skill:
        """Return a Skill by ID."""
        rows = await self._fetch(
            "SELECT document FROM {table} WHERE skill_id = %s", (ref.skill_id,)
        )
        if not rows:
            raise SkillNotFoundError(f"Skill {ref.skill_id!r} was not found")
        return Skill.model_validate(rows[0][0])

    @public
    async def by_name(self, lookup: SkillLookup) -> Skill:
        """Return the active Skill with a name and optional exact version."""
        key = None if lookup.version is None else version_key(lookup.version)
        rows = await self._fetch(
            "SELECT document FROM {table} WHERE name = %s AND state = %s"
            " AND (%s::text IS NULL OR version_key = %s)",
            (lookup.name, _ACTIVE, key, key),
        )
        if not rows:
            raise SkillNotFoundError(
                f"Skill {lookup.name!r} version {lookup.version!r} was not found"
            )
        return _latest(Skill.model_validate(row[0]) for row in rows)

    @public
    async def all(self, query: SkillQuery) -> tuple[Skill, ...]:
        """Return every Skill matching ``query``, filtered inside PostgreSQL and sorted by ID."""
        states = None if query.states is None else [s.value for s in query.states]
        origins = None if query.origins is None else [o.value for o in query.origins]
        rows = await self._fetch(
            "SELECT document FROM {table} WHERE (%s::text[] IS NULL OR state = ANY(%s))"
            " AND (%s::text[] IS NULL OR document->'provenance'->>'origin' = ANY(%s))"
            " ORDER BY skill_id",
            (states, states, origins, origins),
        )
        return tuple(Skill.model_validate(row[0]) for row in rows)

    @public
    async def remove(self, skill: Skill) -> None:
        """Remove ``skill`` if it is still the stored revision."""
        async with self._connection() as connection, connection.transaction():
            cursor = await connection.execute(
                self._sql("DELETE FROM {table} WHERE skill_id = %s AND document = %s RETURNING 1"),
                (skill.skill_id, _document(skill)),
            )
            if await cursor.fetchone() is None:
                await self._missing_or_conflict(connection, skill.skill_id)

    @public
    async def replace_lifecycle(self, transition: LifecycleTransition) -> None:
        """Store the new lifecycle if the previous revision is still stored."""
        current = transition.current
        async with self._connection() as connection, connection.transaction():
            cursor = await connection.execute(
                self._sql(
                    "UPDATE {table} SET state = %s, document = %s"
                    " WHERE skill_id = %s AND document = %s RETURNING 1"
                ),
                (
                    current.lifecycle.state.value,
                    _document(current),
                    current.skill_id,
                    _document(transition.previous),
                ),
            )
            if await cursor.fetchone() is None:
                await self._missing_or_conflict(connection, current.skill_id)

    async def _missing_or_conflict(self, connection: AsyncConnection[Any], skill_id: str) -> None:
        cursor = await connection.execute(
            self._sql("SELECT 1 FROM {table} WHERE skill_id = %s"), (skill_id,)
        )
        if await cursor.fetchone() is None:
            raise SkillNotFoundError(f"Skill {skill_id!r} was not found")
        raise SkillConflictError(f"Skill {skill_id!r} changed concurrently")

    async def _check(self, connection: AsyncConnection[Any], skill: Skill, *, lock: bool) -> None:
        cursor = await connection.execute(
            self._sql(
                "SELECT document FROM {table} WHERE skill_id = %s FOR UPDATE"
                if lock
                else "SELECT document FROM {table} WHERE skill_id = %s"
            ),
            (skill.skill_id,),
        )
        row = await cursor.fetchone()
        existing = Skill.model_validate(row[0]) if row is not None else None
        cursor = await connection.execute(
            self._sql(
                "SELECT skill_id FROM {table} WHERE name = %s AND version_key = %s AND state = %s"
            ),
            (skill.metadata.name, version_key(skill.metadata.version), _ACTIVE),
        )
        _check_write(existing, skill, [peer for (peer,) in await cursor.fetchall()])

    async def _fetch(self, query: str, params: tuple[Any, ...]) -> list[Any]:
        async with self._connection() as connection:
            cursor = await connection.execute(self._sql(query), params)
            return await cursor.fetchall()

    def _sql(self, query: str) -> Any:
        return _sql.SQL(query).format(
            table=self._table, active=self._active_index, legacy=self._legacy_index
        )

    def _connection(self) -> AbstractAsyncContextManager[AsyncConnection[Any]]:
        return _borrow(
            self._pool,
            "PostgreSQL Skill registry operation failed",
            "a concurrent write created a second active revision",
        )


def _document(skill: Skill) -> Any:
    return _Jsonb(skill.model_dump(mode="json"))


__all__ = [
    "PostgresSkillRegistry",
    "PostgresSkillRegistryConfig",
    "PostgresSkillSource",
    "PostgresSkillSourceConfig",
]
