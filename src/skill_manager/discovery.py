"""Bounded Skill discovery backed by the RetrievalLoom hybrid retrieval engine."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, ConfigDict, Field, InstanceOf, StrictStr, model_validator
from retrievalloom import (
    And,
    DeleteRequest,
    DocumentInput,
    EngineSetup,
    Eq,
    IngestionRequest,
    RetrievalEngine,
    RetrievalExecutionConfig,
    RetrievalRequest,
    Scope,
    SourceDescriptor,
    TextRepresentation,
)

from skill_manager._types import version_key
from skill_manager.errors import SkillDiscoveryError
from skill_manager.models import Skill, SkillLifecycleState

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from retrievalloom import FilterExpression, IngestReport

    from skill_manager.requests import (
        DiscoverSkillsRequest,
        IndexSkillsRequest,
        SkillDiscoveryFilters,
    )

_FILTER_FIELDS = {"name": "name", "version": "version", "tag": "tags", "capability": "capabilities"}
_FAILED_OUTCOMES = frozenset({"rejected", "failed"})
DEFAULT_SCOPE = Scope(tenant_id="agskillmanager", collection="skills")
"""The RetrievalLoom scope that `RetrievalLoomDiscoveryProvider` uses by default."""


class DiscoveryProvider(ABC):
    """Extension point for indexed, bounded Skill discovery.

    `SkillManager` keeps the provider's index in sync with the catalog and calls
    `discover` from `SkillManager.discover`. The manager validates every
    result: Skills that are unknown, inactive, filtered out or repeated are
    dropped, and at most ``top_k`` are returned, so a provider only ranks.
    """

    @abstractmethod
    async def index(self, request: IndexSkillsRequest) -> None:
        """Replace the discoverable catalog snapshot."""

    @abstractmethod
    async def discover(self, request: DiscoverSkillsRequest) -> list[Skill]:
        """Return active candidates, most relevant first."""

    async def aclose(self) -> None:  # noqa: B027
        """Release resources the provider owns; the default does nothing."""


def skill_document(skill: Skill) -> str:
    """Return the text that is indexed for ``skill``."""
    return "\n".join(
        (
            skill.metadata.name,
            skill.metadata.description,
            " ".join(skill.metadata.tags),
            "\n".join(skill.instructions),
            " ".join(capability.name for capability in skill.capabilities),
        )
    )


def _document(skill: Skill) -> DocumentInput:
    return DocumentInput(
        id=skill.skill_id,
        source=SourceDescriptor(uri=f"skill://{skill.skill_id}", title=skill.metadata.name),
        metadata={
            "name": skill.metadata.name,
            "version": version_key(skill.metadata.version),
            "tags": list(skill.metadata.tags),
            "capabilities": [capability.name for capability in skill.capabilities],
        },
        representations=[TextRepresentation(text=skill_document(skill))],
    )


def _filter_expression(filters: SkillDiscoveryFilters) -> FilterExpression | None:
    values = filters.model_dump(exclude_none=True)
    if "version" in values:
        values["version"] = version_key(values["version"])
    clauses = [Eq(field=_FILTER_FIELDS[key], value=value) for key, value in values.items()]
    if not clauses:
        return None
    return clauses[0] if len(clauses) == 1 else And(clauses=tuple(clauses))


def _check_report(report: IngestReport) -> None:
    failed = [item for item in report.documents if item.outcome.value in _FAILED_OUTCOMES]
    if failed:
        details = ", ".join(f"{item.document_id}: {item.outcome.value}" for item in failed)
        raise SkillDiscoveryError(f"RetrievalLoom did not index every Skill ({details})")


class RetrievalLoomDiscoveryConfig(BaseModel):
    """The single input of `RetrievalLoomDiscoveryProvider`.

    Attributes:
        engine: A RetrievalLoom engine; the provider initializes it but leaves
            closing it to the caller. Mutually exclusive with ``setup``.
        setup: RetrievalLoom ``EngineSetup`` (config, components such as an
            embedding model, reranker or NLI model, durable stores and
            resources) for an engine the provider creates and closes.
        scope: The tenant, namespace and collection that hold the Skill documents.
        candidate_pool_size: Minimum number of results requested from the
            engine before the provider trims them to ``top_k``.
        execution: Per-retrieval channel toggles, fusion and timeout; the
            engine defaults when unset.
        claims: Access-control claims sent with every retrieval.
        principal: Principal sent with every ingestion, retrieval and deletion.
        ingest_batch_size: Documents per ingestion call; defaults to the
            engine's ``max_documents_per_call`` ingestion limit.

    Raises:
        pydantic.ValidationError: If ``engine`` and ``setup`` are both set.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    engine: RetrievalEngine | None = None
    # InstanceOf: EngineSetup is a dataclass whose annotations only resolve inside RetrievalLoom.
    setup: InstanceOf[EngineSetup] | None = None
    scope: Scope = DEFAULT_SCOPE
    candidate_pool_size: int = Field(default=50, ge=1)
    execution: RetrievalExecutionConfig = Field(default_factory=RetrievalExecutionConfig)
    claims: tuple[StrictStr, ...] = ()
    principal: StrictStr | None = None
    ingest_batch_size: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _engine_or_setup(self) -> Self:
        if self.engine is not None and self.setup is not None:
            raise ValueError("pass either engine or setup, not both")
        return self


class RetrievalLoomDiscoveryProvider(DiscoveryProvider):
    """Discover Skills with a RetrievalLoom `RetrievalEngine`.

    Each active Skill is one RetrievalLoom document whose ID is the Skill ID and
    whose text is `skill_document`. Its name, version, tags and capability names
    are stored as metadata, so discovery filters run inside the engine. The
    default engine runs in memory with keyword, fuzzy and BM25 search; pass an
    ``EngineSetup`` (embedding model, reranker, NLI model or durable stores) or a
    configured ``engine`` for semantic search, reranking and persistence.

    Every result is checked against the indexed catalog, so the provider never
    returns an inactive, filtered-out or unknown Skill. An empty query returns
    the active, filtered Skills ordered by Skill ID.

    Args:
        config: Engine, scope and retrieval options; an in-memory engine by default.
    """

    def __init__(self, config: RetrievalLoomDiscoveryConfig | None = None) -> None:
        config = config if config is not None else RetrievalLoomDiscoveryConfig()
        self._config = config
        self._owns_engine = config.engine is None
        self._engine = (
            config.engine
            if config.engine is not None
            else RetrievalEngine(config.setup if config.setup is not None else EngineSetup())
        )
        self._batch_size = (
            config.ingest_batch_size
            or self._engine.setup.config.ingestion.limits.max_documents_per_call
        )
        self._skills: dict[str, Skill] = {}
        self._lock = asyncio.Lock()
        self._init_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._initialized = False
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._closing = False
        self._closed = False

    @property
    def config(self) -> RetrievalLoomDiscoveryConfig:
        """Return the provider configuration."""
        return self._config

    @property
    def engine(self) -> RetrievalEngine:
        """Return the underlying RetrievalLoom engine."""
        return self._engine

    @property
    def scope(self) -> Scope:
        """Return the RetrievalLoom scope that holds the Skill documents."""
        return self._config.scope

    @asynccontextmanager
    async def _operation(self) -> AsyncGenerator[None]:
        """Track a running operation, so `aclose` never closes the engine under it."""
        if self._closing:
            raise SkillDiscoveryError("the discovery provider is closed")
        self._active += 1
        self._idle.clear()
        try:
            yield
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

    async def _ready(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if not self._initialized:
                try:
                    await self._engine.initialize()
                except Exception as error:
                    raise SkillDiscoveryError(
                        f"RetrievalLoom engine failed to initialize: {type(error).__name__}"
                    ) from error
                self._initialized = True

    async def index(self, request: IndexSkillsRequest) -> None:
        """Ingest new and changed active Skills and delete Skills no longer active."""
        active = {
            skill.skill_id: skill
            for skill in request.skills
            if skill.lifecycle.state is SkillLifecycleState.ACTIVE
        }
        config = self._config
        async with self._operation(), self._lock:
            await self._ready()
            changed = [
                _document(skill)
                for skill_id, skill in active.items()
                if self._skills.get(skill_id) != skill
            ]
            removed = tuple(sorted(set(self._skills) - set(active)))
            try:
                for start in range(0, len(changed), self._batch_size):
                    report = await self._engine.ingest(
                        IngestionRequest(
                            documents=tuple(changed[start : start + self._batch_size]),
                            scope=config.scope,
                            principal=config.principal,
                        )
                    )
                    _check_report(report)
                if removed:
                    await self._engine.delete(
                        DeleteRequest(
                            document_ids=removed, scope=config.scope, principal=config.principal
                        )
                    )
            except SkillDiscoveryError:
                raise
            except Exception as error:
                raise SkillDiscoveryError(
                    f"RetrievalLoom could not index the Skill catalog: {type(error).__name__}"
                ) from error
            self._skills = active

    async def discover(self, request: DiscoverSkillsRequest) -> list[Skill]:
        """Return at most ``request.top_k`` active Skills in RetrievalLoom relevance order."""
        async with self._operation():
            return await self._discover(request)

    async def _discover(self, request: DiscoverSkillsRequest) -> list[Skill]:
        skills = self._skills
        if not request.query:
            matches = sorted(
                (skill for skill in skills.values() if request.matches(skill)),
                key=lambda skill: skill.skill_id,
            )
            return matches[: request.top_k]
        await self._ready()
        config = self._config
        try:
            result = await self._engine.retrieve(
                RetrievalRequest(
                    query=request.query,
                    scope=config.scope,
                    filters=_filter_expression(request.filters),
                    top_k=max(request.top_k, config.candidate_pool_size),
                    claims=config.claims,
                    principal=config.principal,
                    execution=config.execution,
                )
            )
        except Exception as error:
            raise SkillDiscoveryError(
                f"RetrievalLoom Skill retrieval failed: {type(error).__name__}"
            ) from error
        ranked: dict[str, Skill] = {}
        for evidence in result.evidence:
            for source in evidence.sources:
                skill = skills.get(source.document_id)
                if skill is not None and request.matches(skill):
                    ranked.setdefault(skill.skill_id, skill)
                    if len(ranked) == request.top_k:
                        return list(ranked.values())
        return list(ranked.values())

    async def aclose(self) -> None:
        """Close the engine if the provider created it; closing again does nothing.

        New operations raise `SkillDiscoveryError` from the moment closing
        starts; running `index` and `discover` calls finish first. An engine
        passed in the config is never closed: its owner closes it.

        Raises:
            SkillDiscoveryError: If the owned engine fails to close; the
                provider is closed regardless.
        """
        async with self._close_lock:
            if self._closed:
                return
            self._closing = True
            await self._idle.wait()
            self._closed = True
            if not self._owns_engine:
                return
            try:
                await self._engine.close()
            except Exception as error:
                raise SkillDiscoveryError(
                    f"RetrievalLoom engine failed to close: {type(error).__name__}"
                ) from error


__all__ = [
    "DEFAULT_SCOPE",
    "DiscoveryProvider",
    "RetrievalLoomDiscoveryConfig",
    "RetrievalLoomDiscoveryProvider",
    "skill_document",
]
