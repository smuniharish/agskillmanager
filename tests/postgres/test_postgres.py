from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from psycopg import OperationalError, errors, sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from skill_manager import (
    ApproveSkillRequest,
    DeleteSkillDocumentRequest,
    LifecycleTransition,
    LoadSkillRequest,
    RegisterSkillRequest,
    SaveSkillDocumentRequest,
    SkillConflictError,
    SkillLifecycleState,
    SkillLookup,
    SkillManager,
    SkillManagerSetup,
    SkillNotFoundError,
    SkillRef,
    SkillSourceError,
    SkillSourceLimitError,
    SourceLimits,
    dump_skill_yaml,
)
from skill_manager.postgres import (
    PostgresSkillRegistry,
    PostgresSkillRegistryConfig,
    PostgresSkillSource,
    PostgresSkillSourceConfig,
    _borrow,
)
from skill_manager.testing import SkillRegistryContract, SkillSourceContract
from tests.helpers import make_skill

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from psycopg import AsyncConnection

    from skill_manager import Skill

DSN = os.getenv("SKILL_MANAGER_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.postgres
needs_database = pytest.mark.skipif(not DSN, reason="set SKILL_MANAGER_TEST_POSTGRES_DSN")
PENDING = SkillLifecycleState.PENDING_APPROVAL


def run(test: Callable[[AsyncConnectionPool[Any]], Awaitable[None]]) -> None:
    """Run ``test`` with an open pool on the selector loop psycopg needs on Windows."""

    async def main() -> None:
        assert DSN
        async with AsyncConnectionPool(DSN, open=False) as pool:
            await test(pool)

    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)


async def drop(pool: AsyncConnectionPool[Any], table: str) -> None:
    async with pool.connection() as connection:
        await connection.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


class OwnedRegistry(PostgresSkillRegistry):
    async def aclose(self) -> None:
        await drop(self._pool, self._table_name)
        await super().aclose()


class OwnedSource(PostgresSkillSource):
    async def aclose(self) -> None:
        await drop(self._pool, self._table_name)
        await super().aclose()


async def open_pool() -> AsyncConnectionPool[Any]:
    assert DSN
    pool = AsyncConnectionPool(DSN, open=False)
    await pool.open(wait=True)
    return pool


@needs_database
class TestPostgresRegistry(SkillRegistryContract):
    loop_factory = asyncio.SelectorEventLoop

    async def make_registry(self) -> PostgresSkillRegistry:
        registry = OwnedRegistry(
            PostgresSkillRegistryConfig(
                pool=await open_pool(), table=f"test_registry_{uuid4().hex}", owns_pool=True
            )
        )
        await registry.ensure_schema()
        return registry


@needs_database
class TestPostgresSource(SkillSourceContract):
    loop_factory = asyncio.SelectorEventLoop

    async def make_source(self, limits: SourceLimits) -> PostgresSkillSource:
        source = OwnedSource(
            PostgresSkillSourceConfig(
                pool=await open_pool(),
                table=f"test_source_{uuid4().hex}",
                source_id="db",
                owns_pool=True,
                max_documents=limits.max_documents,
                max_document_bytes=limits.max_document_bytes,
            )
        )
        await source.ensure_schema()
        return source


def test_table_identifiers() -> None:
    pool = AsyncConnectionPool(open=False)
    for bad in ("", "a; DROP TABLE users", "x" * 64, "public.skills"):
        with pytest.raises(ValidationError, match="identifier"):
            PostgresSkillSourceConfig(pool=pool, table=bad)
        with pytest.raises(ValidationError, match="identifier"):
            PostgresSkillRegistryConfig(pool=pool, table=bad)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (errors.UniqueViolation("duplicate"), SkillConflictError),
        (OperationalError("offline"), SkillSourceError),
    ],
)
async def test_database_errors_are_translated(
    error: Exception, expected: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = AsyncConnectionPool(open=False)

    @asynccontextmanager
    async def fail() -> AsyncGenerator[None]:
        raise error
        yield

    monkeypatch.setattr(pool, "connection", fail)
    with pytest.raises(expected):
        async with _borrow(pool, "database unavailable"):
            pytest.fail("connection should not open")
    await pool.close()


async def test_borrowed_pool_is_not_closed() -> None:
    pool = AsyncConnectionPool(open=False)
    await PostgresSkillSource(PostgresSkillSourceConfig(pool=pool)).aclose()
    await PostgresSkillRegistry(PostgresSkillRegistryConfig(pool=pool)).aclose()
    await pool.close()


def test_errors_never_reveal_the_connection_string() -> None:
    secret = "hunter2-" + uuid4().hex
    # Nothing listens on port 1, so the failure never depends on server auth rules.
    dsn = make_conninfo(host="127.0.0.1", port=1, user="agsm", password=secret, dbname="agsm")

    async def main() -> None:
        pool = AsyncConnectionPool(dsn, open=False, timeout=1)
        await pool.open()
        registry = PostgresSkillRegistry(PostgresSkillRegistryConfig(pool=pool, owns_pool=True))
        try:
            with pytest.raises(SkillSourceError) as caught:
                await registry.get(SkillRef(skill_id=make_skill().skill_id))
            assert str(caught.value) == "PostgreSQL Skill registry operation failed: PoolTimeout"
            assert secret not in repr(caught.value)
        finally:
            await registry.aclose()
        await registry.aclose()
        assert pool.closed

    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)


@needs_database
def test_two_registries_compare_and_swap_through_the_database() -> None:
    async def scenario(pool: AsyncConnectionPool[Any]) -> None:
        table = f"test_cas_{uuid4().hex}"
        first = OwnedRegistry(PostgresSkillRegistryConfig(pool=pool, table=table))
        assert DSN
        async with AsyncConnectionPool(DSN, open=False) as other:
            second = PostgresSkillRegistry(PostgresSkillRegistryConfig(pool=other, table=table))
            await first.ensure_schema()
            await second.ensure_schema()
            try:
                pending = make_skill(version="1.0", state=PENDING)
                await first.put(pending)
                stale = await second.get(SkillRef(skill_id=pending.skill_id))
                active = stale.replace(lifecycle=stale.lifecycle.replace(state="ACTIVE"))
                await first.replace_lifecycle(LifecycleTransition(previous=pending, current=active))
                with pytest.raises(SkillConflictError):
                    await second.remove(stale)
                with pytest.raises(SkillConflictError):
                    await second.replace_lifecycle(
                        LifecycleTransition(previous=stale, current=active)
                    )
                assert await second.by_name(SkillLookup(name=active.metadata.name)) == active
                assert (
                    await second.by_name(SkillLookup(name=active.metadata.name, version="1.0.0"))
                    == active
                )
                with pytest.raises(SkillConflictError):
                    await second.put(make_skill(version="1.0.0"))
                renamed = active.replace(revision=2, metadata=active.metadata.replace(name="x"))
                with pytest.raises(SkillConflictError):
                    await second.put(renamed)
                await first.remove(active)
                with pytest.raises(SkillNotFoundError):
                    await second.remove(active)
            finally:
                await first.aclose()

    run(scenario)


class UncheckedRegistry(OwnedRegistry):
    """Skip the pre-write check, as a writer racing between check and upsert would."""

    async def _check(self, connection: AsyncConnection[Any], skill: Skill, *, lock: bool) -> None:
        del connection, skill, lock


@needs_database
def test_the_upsert_itself_refuses_a_lost_race() -> None:
    async def scenario(pool: AsyncConnectionPool[Any]) -> None:
        registry = UncheckedRegistry(
            PostgresSkillRegistryConfig(pool=pool, table=f"test_race_{uuid4().hex}")
        )
        await registry.ensure_schema()
        try:
            skill = make_skill()
            newer = skill.replace(revision=2, instructions=("Newer.",))
            await registry.put(newer)
            with pytest.raises(SkillConflictError, match="changed concurrently"):
                await registry.put(skill)
            with pytest.raises(SkillConflictError, match="second active revision"):
                await registry.put(make_skill())
            assert await registry.get(SkillRef(skill_id=skill.skill_id)) == newer
        finally:
            await registry.aclose()

    run(scenario)


@needs_database
def test_a_2x_table_is_upgraded_in_place() -> None:
    async def scenario(pool: AsyncConnectionPool[Any]) -> None:
        table = f"test_{uuid4().hex}_{'x' * 25}"
        legacy = f"sm_active_{sha256(table.encode()).hexdigest()[:32]}"
        skill = make_skill(version="1.0")
        async with pool.connection() as connection:
            await connection.execute(
                sql.SQL(
                    "CREATE TABLE {} (skill_id text PRIMARY KEY, name text NOT NULL,"
                    " version text NOT NULL, revision integer NOT NULL, state text NOT NULL,"
                    " document jsonb NOT NULL)"
                ).format(sql.Identifier(table))
            )
            await connection.execute(
                sql.SQL(
                    "CREATE UNIQUE INDEX {} ON {} (name, version) WHERE state = 'ACTIVE'"
                ).format(sql.Identifier(legacy), sql.Identifier(table))
            )
            await connection.execute(
                sql.SQL(
                    "INSERT INTO {} (skill_id, name, version, revision, state, document)"
                    " VALUES (%s, %s, %s, %s, %s, %s)"
                ).format(sql.Identifier(table)),
                (
                    skill.skill_id,
                    skill.metadata.name,
                    "1.0",
                    skill.revision,
                    "ACTIVE",
                    Jsonb(skill.model_dump(mode="json")),
                ),
            )
        registry = OwnedRegistry(PostgresSkillRegistryConfig(pool=pool, table=table))
        try:
            await registry.ensure_schema()
            await registry.ensure_schema()
            assert (
                await registry.by_name(SkillLookup(name=skill.metadata.name, version="1")) == skill
            )
            async with pool.connection() as connection:
                cursor = await connection.execute(
                    "SELECT indexname FROM pg_indexes"
                    " WHERE schemaname = current_schema() AND tablename = %s"
                    " AND indexdef LIKE %s",
                    (table, "% WHERE %"),
                )
                indexes = [name for (name,) in await cursor.fetchall()]
            assert len(indexes) == 1
            assert indexes[0] not in {legacy, table}
            assert len(indexes[0]) <= 63
            with pytest.raises(SkillConflictError):
                await registry.put(make_skill(version="1.0.0"))
        finally:
            await registry.aclose()

    run(scenario)


@needs_database
def test_a_migration_with_equivalent_active_versions_needs_the_operator() -> None:
    async def scenario(pool: AsyncConnectionPool[Any]) -> None:
        table = f"test_collide_{uuid4().hex}"
        short, full = make_skill(version="1.0"), make_skill(version="1.0.0")
        secret = make_skill(version="2.0", instructions=("Token sk-live-hunter2.",))
        async with pool.connection() as connection:
            await connection.execute(
                sql.SQL(
                    "CREATE TABLE {} (skill_id text PRIMARY KEY, name text NOT NULL,"
                    " version text NOT NULL, revision integer NOT NULL, state text NOT NULL,"
                    " document jsonb NOT NULL)"
                ).format(sql.Identifier(table))
            )
            for skill in (short, full, secret):
                await connection.execute(
                    sql.SQL(
                        "INSERT INTO {} (skill_id, name, version, revision, state, document)"
                        " VALUES (%s, %s, %s, %s, 'ACTIVE', %s)"
                    ).format(sql.Identifier(table)),
                    (
                        skill.skill_id,
                        skill.metadata.name,
                        skill.metadata.version,
                        skill.revision,
                        Jsonb(skill.model_dump(mode="json")),
                    ),
                )
        registry = OwnedRegistry(PostgresSkillRegistryConfig(pool=pool, table=table))
        try:
            with pytest.raises(SkillConflictError, match="call ensure_schema again") as caught:
                await registry.ensure_schema()
            message = str(caught.value)
            assert f"{short.skill_id} (1.0)" in message
            assert f"{full.skill_id} (1.0.0)" in message
            assert "1 groups" in message
            assert "hunter2" not in message
            # The failed upgrade changed nothing: no column was added, no row was removed.
            async with pool.connection() as connection:
                cursor = await connection.execute(
                    "SELECT count(*) FROM information_schema.columns"
                    " WHERE table_name = %s AND column_name = 'version_key'",
                    (table,),
                )
                assert await cursor.fetchone() == (0,)
                cursor = await connection.execute(
                    sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
                )
                assert await cursor.fetchone() == (3,)
                # The operator keeps one ACTIVE revision per group, then retries.
                await connection.execute(
                    sql.SQL("UPDATE {} SET state = 'REJECTED' WHERE skill_id = %s").format(
                        sql.Identifier(table)
                    ),
                    (full.skill_id,),
                )
            await registry.ensure_schema()
            lookup = SkillLookup(name=short.metadata.name, version="1.0.0")
            assert await registry.by_name(lookup) == short
        finally:
            await registry.aclose()

    run(scenario)


@needs_database
def test_oversized_stored_documents_are_never_transferred_by_writes() -> None:
    async def scenario(pool: AsyncConnectionPool[Any]) -> None:
        table = f"test_oversized_{uuid4().hex}"
        source = OwnedSource(
            PostgresSkillSourceConfig(pool=pool, table=table, max_document_bytes=600)
        )
        await source.ensure_schema()
        try:
            skill = make_skill("huge")
            stored = "x" * 700
            async with pool.connection() as connection:
                await connection.execute(
                    sql.SQL(
                        "INSERT INTO {} (source_id, skill_id, document) VALUES (%s, %s, %s)"
                    ).format(sql.Identifier(table)),
                    (source.source_id, skill.skill_id, stored),
                )
            with pytest.raises(SkillSourceLimitError, match="repair or remove it") as caught:
                await source.save(save(skill, stored))
            assert stored not in str(caught.value)
            with pytest.raises(SkillSourceLimitError, match="repair or remove it"):
                await source.delete(
                    DeleteSkillDocumentRequest(skill_id=skill.skill_id, expected=stored)
                )
            with pytest.raises(SkillSourceLimitError, match="600-byte"):
                await source.read(SkillRef(skill_id=skill.skill_id))
            async with pool.connection() as connection:
                cursor = await connection.execute(
                    sql.SQL("SELECT document FROM {} WHERE skill_id = %s").format(
                        sql.Identifier(table)
                    ),
                    (skill.skill_id,),
                )
                assert await cursor.fetchone() == (stored,)
        finally:
            await source.aclose()

    run(scenario)


def save(skill: Skill, expected: str | None = None) -> SaveSkillDocumentRequest:
    return SaveSkillDocumentRequest(
        skill_id=skill.skill_id, document=dump_skill_yaml(skill), expected=expected
    )


@needs_database
def test_source_limits_are_enforced_before_writing_and_on_read() -> None:
    async def scenario(pool: AsyncConnectionPool[Any]) -> None:
        table = f"test_limits_{uuid4().hex}"
        source = OwnedSource(
            PostgresSkillSourceConfig(
                pool=pool, table=table, max_document_bytes=600, max_documents=2
            )
        )
        await source.ensure_schema()
        try:
            small, large = make_skill("small"), make_skill("large", description="x" * 700)
            huge = make_skill("huge")
            await source.save(save(small))
            with pytest.raises(SkillSourceLimitError, match="600-byte"):
                await source.save(save(large))
            await source.save(save(make_skill("second")))
            with pytest.raises(SkillSourceLimitError, match="2 documents"):
                await source.save(save(make_skill("third")))
            # Replacing a stored document is allowed at capacity.
            changed = small.replace(instructions=("Changed.",))
            await source.save(save(changed, dump_skill_yaml(small)))
            assert await source.read(SkillRef(skill_id=small.skill_id)) == dump_skill_yaml(changed)
            # Rows written by other tools are still bounded when read.
            async with pool.connection() as connection:
                await connection.execute(
                    sql.SQL(
                        "INSERT INTO {} (source_id, skill_id, document) VALUES (%s, %s, %s)"
                    ).format(sql.Identifier(table)),
                    (source.source_id, huge.skill_id, "x" * 700),
                )
            with pytest.raises(SkillSourceError, match="600-byte"):
                await source.read(SkillRef(skill_id=huge.skill_id))
            with pytest.raises(SkillSourceError, match="more than 2 documents"):
                await source.load()
            wider = PostgresSkillSource(
                PostgresSkillSourceConfig(
                    pool=pool, table=table, max_document_bytes=600, max_documents=3
                )
            )
            snapshot = await wider.load()
            assert "600-byte" in snapshot.errors[huge.skill_id]
            assert len(snapshot.documents) == 2
        finally:
            await source.aclose()
        with pytest.raises(SkillSourceError, match="cannot load"):
            await source.load()

    run(scenario)


@needs_database
def test_stale_writers_cannot_overwrite_newer_documents() -> None:
    async def scenario(pool: AsyncConnectionPool[Any]) -> None:
        table = f"test_stale_{uuid4().hex}"
        first = OwnedSource(PostgresSkillSourceConfig(pool=pool, table=table))
        second = PostgresSkillSource(PostgresSkillSourceConfig(pool=pool, table=table))
        await first.ensure_schema()
        try:
            base = make_skill()
            await first.save(save(base))
            # Re-saving the stored document is an idempotent no-op ...
            await second.save(save(base))
            # ... but creating over a document that exists is a conflict.
            with pytest.raises(SkillConflictError):
                await second.save(save(base.replace(instructions=("Other.",))))
            newer = base.replace(instructions=("Newer.",))
            await first.save(save(newer, dump_skill_yaml(base)))
            with pytest.raises(SkillConflictError):
                await second.save(
                    save(base.replace(instructions=("Stale.",)), dump_skill_yaml(base))
                )
            with pytest.raises(SkillConflictError):
                await second.delete(
                    DeleteSkillDocumentRequest(
                        skill_id=base.skill_id, expected=dump_skill_yaml(base)
                    )
                )
            assert await first.read(SkillRef(skill_id=base.skill_id)) == dump_skill_yaml(newer)
            await second.delete(
                DeleteSkillDocumentRequest(skill_id=base.skill_id, expected=dump_skill_yaml(newer))
            )
            assert await first.read(SkillRef(skill_id=base.skill_id)) is None
        finally:
            await first.aclose()

    run(scenario)


@needs_database
def test_concurrent_inserts_never_exceed_capacity() -> None:
    async def scenario(pool: AsyncConnectionPool[Any]) -> None:
        table = f"test_capacity_{uuid4().hex}"
        owner = OwnedSource(PostgresSkillSourceConfig(pool=pool, table=table, max_documents=3))
        await owner.ensure_schema()
        writers = [
            PostgresSkillSource(PostgresSkillSourceConfig(pool=pool, table=table, max_documents=3))
            for _ in range(8)
        ]
        try:
            outcomes = await asyncio.gather(
                *(
                    writer.save(save(make_skill(f"skill-{index}")))
                    for index, writer in enumerate(writers)
                ),
                return_exceptions=True,
            )
            assert outcomes.count(None) == 3
            assert all(isinstance(o, SkillSourceLimitError) for o in outcomes if o is not None)
            assert len((await owner.load()).documents) == 3
        finally:
            await owner.aclose()

    run(scenario)


@needs_database
def test_two_managers_share_a_postgres_registry() -> None:
    async def scenario(pool: AsyncConnectionPool[Any]) -> None:
        registry = OwnedRegistry(
            PostgresSkillRegistryConfig(pool=pool, table=f"test_shared_{uuid4().hex}")
        )
        await registry.ensure_schema()
        try:
            async with (
                SkillManager(SkillManagerSetup(registry=registry)) as first,
                SkillManager(SkillManagerSetup(registry=registry)) as second,
            ):
                pending = await first.register_skill(
                    RegisterSkillRequest(skill=make_skill(state=PENDING))
                )
                outcomes = await asyncio.gather(
                    first.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id)),
                    second.approve_skill(ApproveSkillRequest(skill_id=pending.skill_id)),
                    return_exceptions=True,
                )
                (winner,) = [outcome for outcome in outcomes if not isinstance(outcome, Exception)]
                assert len([outcome for outcome in outcomes if isinstance(outcome, Exception)]) == 1
                load = LoadSkillRequest(name_or_skill_id=pending.skill_id)
                assert await first.load(load) == await second.load(load) == winner
        finally:
            await registry.aclose()

    run(scenario)
