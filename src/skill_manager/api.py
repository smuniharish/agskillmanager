"""Async application facade for Skill lifecycle management."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, OrderedDict, deque
from datetime import UTC, datetime
from hashlib import sha256
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Self, TypedDict
from uuid import UUID

from agxai import DecisionType, EvidenceType
from feedback_manager import (
    CloseFeedbackRequest,
    FeedbackCategory,
    FeedbackEvent,
    FeedbackIdRequest,
    FeedbackManager,
    FeedbackQuery,
    FeedbackSource,
    FeedbackStatus,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)
from mcp_capability_router import Capability, MCPCapabilityRouterError, RetrieveRequest
from pydantic import BaseModel, ValidationError
from refresh_engine import (
    AsyncScheduler,
    RefreshError,
    RefreshRequest,
    RefreshResult,
    RefreshStatus,
    SchedulerConfig,
    TriggerSource,
)

from skill_manager._async import run_to_completion
from skill_manager._boundary import (
    WITHHELD,
    CheckedRegistry,
    checked_snapshot,
    is_package_component,
    public_locator,
)
from skill_manager._frozen import thaw
from skill_manager._lifecycle import Lifecycle
from skill_manager._redaction import describe, public
from skill_manager._types import new_skill_id
from skill_manager._xai import EvidenceLedger, default_runtime, evidence_run
from skill_manager.config import SkillManagerConfig, SkillManagerSetup
from skill_manager.discovery import RetrievalLoomDiscoveryProvider
from skill_manager.errors import (
    CapabilityResolutionError,
    SkillApprovalError,
    SkillBundleError,
    SkillConflictError,
    SkillCreationDisabledError,
    SkillDiscoveryError,
    SkillGenerationError,
    SkillGovernanceError,
    SkillLifecycleError,
    SkillManagerClosedError,
    SkillManagerError,
    SkillNotFoundError,
    SkillRejectionError,
    SkillRollbackError,
    SkillSourceError,
    SkillSourceLimitError,
    SkillValidationError,
)
from skill_manager.generation import SkillFeedback, SkillGenerationRequest
from skill_manager.models import (
    Skill,
    SkillBundle,
    SkillGovernance,
    SkillLifecycle,
    SkillLifecycleState,
    SkillOrigin,
)
from skill_manager.observability import (
    NoOpSkillObservabilitySink,
    SkillObservabilityEvent,
    SkillObservabilityValue,
)
from skill_manager.registry import InMemorySkillRegistry
from skill_manager.requests import (
    ApproveSkillRequest,
    BuildBundleRequest,
    DiscoverSkillsRequest,
    GenerateSkillRequest,
    IndexSkillsRequest,
    LifecycleTransition,
    LoadSkillRequest,
    RegisterSkillRequest,
    RejectSkillRequest,
    RemoveSkillRequest,
    ScheduleRefreshRequest,
    SkillDiscoveryFilters,
    SkillLookup,
    SkillQuery,
    SkillRef,
    SkillYamlDocument,
)
from skill_manager.resolution import _resolve
from skill_manager.sources import (
    DeleteSkillDocumentRequest,
    SaveSkillDocumentRequest,
    SourceLimits,
)
from skill_manager.validation import _summarize, dump_skill_yaml, parse_skill_yaml

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager

    from agxai import XAIRuntime

    from skill_manager._xai import EvidenceValue, Recorder
    from skill_manager.sources import SkillSource, SkillSourceSnapshot

logger = logging.getLogger(__name__)
_SKILL_TARGET = FeedbackTargetType("skill")
_NO_FILTERS = SkillDiscoveryFilters()
_ACTIVE = SkillQuery(states=frozenset({SkillLifecycleState.ACTIVE}))
_PENDING = SkillLifecycleState.PENDING_APPROVAL
_OPEN = frozenset({FeedbackStatus.RECEIVED, FeedbackStatus.ACKNOWLEDGED, FeedbackStatus.HANDLED})
_RESOLVED = frozenset({FeedbackStatus.RESOLVED})
_REJECTED = frozenset({FeedbackStatus.REJECTED})
# The terminal status that records each decision.
_CLOSED = {True: FeedbackStatus.RESOLVED, False: FeedbackStatus.REJECTED}
# Decision events searched when a decision is retried without an idempotency key.
_DECISION_EVENT_LIMIT = 100
# Requests whose execution context scopes feedback and correlates AGXAI runs.
type _Scoped = ApproveSkillRequest | RejectSkillRequest | GenerateSkillRequest
# Lifecycle changes a reloaded document may apply to the stored revision.
_ADVANCES = frozenset(
    {
        (_PENDING, SkillLifecycleState.ACTIVE),
        (_PENDING, SkillLifecycleState.REJECTED),
    }
)
# Failures a source raises before changing anything, so there is nothing to restore.
_REFUSED = (SkillConflictError, SkillSourceLimitError)


class SkillManager:
    """Manage the Skill lifecycle and hand resolved Skills to any agent framework.

    The manager validates, stores, discovers, governs and composes Skills. It
    never executes a Skill or runs an agent, so it works with LangGraph, CrewAI,
    Agno or plain Python alike. Every collaborator is an injected, fully built
    instance, so each downstream package keeps all of its own options, and
    every operation takes one validated request object.

    Mutations of one manager are serialized and run to completion even when
    the caller is cancelled. Registration, generation and removal write the
    Skill's source document, then the registry; approval and rejection
    compare-and-swap the registry, then write the document. The two stores
    are independent, so this is not an atomic transaction but a compensated
    one. A failure restores the exact previous state of the step already
    taken, and a registry write that failed yet was applied is completed
    instead. When a restore fails too, `SkillRollbackError` carries both
    failures.

    Several managers, in any process, may share sources and a registry.
    Source writes are conditional on the document this manager read, under a
    lock of the source (a file lock, or a PostgreSQL advisory lock), and
    registry writes are compare-and-swap operations, so a stale manager
    raises `SkillConflictError` instead of overwriting newer work; `refresh`
    then reloads the sources. Locks are never nested: the manager's own
    mutation lock is taken first, then each store's lock for one call.

    Errors raised to callers are sanitized: messages of injected components
    and third-party libraries are withheld and replaced by an error of the
    same category naming only the original type, and the whole
    ``__cause__``/``__context__`` chain and every exception-group member is
    scrubbed the same way, so a formatted traceback holds no foreign message.
    What custom sources and registries return is revalidated before it is
    used.

    Every governed operation (registration, generation, approval, rejection,
    removal, discovery, bundle composition and source loading) runs in an
    AGXAI run and records its evidence and decision; a change is applied
    only after its evidence is recorded, and `SkillEvidenceError` refuses it
    otherwise.

    Use it as an async context manager, or call `aclose` when done:

    ```python
    source = FilesystemSkillSource(FilesystemSkillSourceConfig(root="skills"))
    async with SkillManager(SkillManagerSetup(sources=(source,))) as manager:
        skill = await manager.load(LoadSkillRequest(name_or_skill_id="summarize-ticket"))
    ```

    Args:
        setup: Policy and collaborators; every default when omitted. The
            manager owns and closes only the defaults it creates.
    """

    def __init__(self, setup: SkillManagerSetup | None = None) -> None:
        setup = setup if setup is not None else SkillManagerSetup()
        self._setup = setup
        self._config = setup.config
        self._sources = setup.sources
        # Read once: a source's ID was validated by the setup and must not change.
        self._source_ids = tuple(source.source_id for source in self._sources)
        self._source_by_id = dict(zip(self._source_ids, self._sources, strict=True))
        self._trusted_sources = frozenset(
            source_id
            for source_id, source in zip(self._source_ids, self._sources, strict=True)
            if is_package_component(source)
        )
        registry = setup.registry if setup.registry is not None else InMemorySkillRegistry()
        self._registry = registry if is_package_component(registry) else CheckedRegistry(registry)
        self._discovery = (
            setup.discovery if setup.discovery is not None else RetrievalLoomDiscoveryProvider()
        )
        self._feedback = (
            setup.feedback_manager if setup.feedback_manager is not None else FeedbackManager()
        )
        self._observability = (
            setup.observability_sink
            if setup.observability_sink is not None
            else NoOpSkillObservabilitySink()
        )
        self._xai = setup.xai_runtime if setup.xai_runtime is not None else default_runtime()
        self._evidence_ledger = EvidenceLedger()
        # Closers of the defaults the manager created, in closing order; each is
        # dropped once it succeeds, so a retried `aclose` closes only what is left.
        self._unreleased: list[Callable[[], Awaitable[None]]] = [
            close
            for close, injected in (
                (self._discovery.aclose, setup.discovery),
                (self._feedback.aclose, setup.feedback_manager),
                (self._registry.aclose, setup.registry),
                (self._xai.close, setup.xai_runtime),
            )
            if injected is None
        ]
        self._observability_errors: deque[str] = deque(maxlen=self._config.error_history_size)
        self._source_errors: dict[str, str] = {}
        self._owner: dict[str, str] = {}
        self._documents: dict[str, dict[str, str]] = {}
        # Fingerprint of the document this manager last read or wrote, per Skill ID.
        self._fingerprints: dict[str, str] = {}
        self._mutation_lock = asyncio.Lock()
        self._reindex_lock = asyncio.Lock()
        self._scheduler_lock = asyncio.Lock()
        self._capabilities: OrderedDict[str, Capability] = OrderedDict()
        self._capability_epoch = 0
        self._catalog_version = 0
        self._index_dirty = True
        self._loaded = False
        self._scheduler: AsyncScheduler | None = None
        self._lifecycle = Lifecycle(lambda: SkillManagerClosedError("the SkillManager is closed"))

    async def __aenter__(self) -> Self:
        """Return the manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the manager."""
        await self.aclose()

    @property
    def setup(self) -> SkillManagerSetup:
        """Return the immutable setup the manager was built with."""
        return self._setup

    @property
    def config(self) -> SkillManagerConfig:
        """Return the immutable policy of this manager."""
        return self._config

    @property
    def xai_runtime(self) -> XAIRuntime:
        """Return the AGXAI runtime receiving the evidence of governed operations.

        It is the configured ``xai_runtime``, or the strict in-memory runtime
        the manager created and closes.
        """
        return self._xai

    @property
    def source_errors(self) -> Mapping[str, str]:
        """Return the latest sanitized per-source and per-document load errors.

        Keys are source IDs, or ``source_id:locator`` for a single document.
        Locators and reasons of the package's own sources are shown; a custom
        source's locator is replaced by ``document-<digest>`` and its reason
        is withheld, and a whole-source failure of a custom source shows only
        the error type.
        """
        return MappingProxyType(dict(self._source_errors))

    @property
    def observability_errors(self) -> tuple[str, ...]:
        """Return recent observability-sink failures as ``"<event>: <error type>"``.

        These failures never interrupt a Skill operation. AGXAI evidence is
        not best-effort: its failures raise `SkillEvidenceError`.
        """
        return tuple(self._observability_errors)

    @public
    async def load(self, request: LoadSkillRequest) -> Skill:
        """Return a Skill by immutable ID, or the active Skill with a name and optional version.

        Raises:
            SkillNotFoundError: If no Skill matches.
            SkillSourceError: If nothing matches and a source failed to load,
                so the Skill may exist in the unreadable source.
        """
        async with self._lifecycle.operation():
            await self._ensure_loaded()
            return await self._lookup(request)

    @public
    async def discover(self, request: DiscoverSkillsRequest) -> list[Skill]:
        """Return at most ``request.top_k`` active Skills ranked for ``request.query``.

        The provider's ranking is kept; results that are unknown to the
        catalog, inactive, filtered out or repeated are dropped, and the
        catalog's copy of each Skill is returned.

        Raises:
            SkillDiscoveryError: If the provider fails or returns a non-Skill.
        """
        async with self._lifecycle.operation(), self._evidence_run("discover_skills") as evidence:
            await self._ensure_loaded()
            await self._reindex_if_needed()
            results = await self._discovery.discover(request)
            matches: list[Skill] = []
            seen: set[str] = set()
            for item in results:
                if not isinstance(item, Skill):
                    raise SkillDiscoveryError("discovery provider returned a non-Skill result")
                if item.skill_id in seen:
                    continue
                seen.add(item.skill_id)
                stored = await self._find(item.skill_id)
                if stored is not None and request.matches(stored):
                    matches.append(stored)
                    if len(matches) == request.top_k:
                        break
            await evidence.record(
                evidence_type=EvidenceType.RETRIEVAL_DOCUMENT,
                decision_type=DecisionType.ROUTING,
                summary=f"discovered {len(matches)} of at most {request.top_k} Skills",
                metadata={
                    "query_length": len(request.query),
                    "requested_top_k": request.top_k,
                    "filtered": request.filters != _NO_FILTERS,
                    "result_skill_ids": ",".join(skill.skill_id for skill in matches),
                },
            )
            await self._emit(
                "skill.discovery.completed",
                query_length=len(request.query),
                requested_top_k=request.top_k,
                result_count=len(matches),
                filtered=request.filters != _NO_FILTERS,
            )
            return matches

    @public
    async def register_skill(self, request: RegisterSkillRequest) -> Skill:
        """Validate, govern, register and persist one Skill revision.

        Agent Skills are held in ``PENDING_APPROVAL`` when human approval is
        required. An approval event carried by the Skill must cover exactly
        this Skill ID, revision and content.

        Returns:
            The registered Skill, with its governed lifecycle state.

        Raises:
            SkillCreationDisabledError: If agent Skills are disabled.
            SkillLifecycleError: If the Skill is ``REJECTED``; only
                `reject_skill` records rejections.
            SkillGovernanceError: If the carried approval does not cover this revision.
            SkillValidationError: If the validator rejects the Skill.
            SkillConflictError: If the revision conflicts with the catalog or
                belongs to another source.
            SkillSourceError: If persistence fails.
            SkillRollbackError: If a failed write could not be undone.
        """
        async with self._lifecycle.operation(), self._evidence_run("register_skill") as evidence:
            await self._ensure_loaded()
            skill = await self._register(
                request.skill,
                request.source_id,
                evidence,
                evidence_type=EvidenceType.STATE,
                facts={},
            )
            await self._emit_registered(skill)
            return skill

    @public
    async def generate_skill(self, request: GenerateSkillRequest) -> Skill:
        """Generate, govern and register an agent Skill; it is never approved implicitly.

        With ``parent_skill_id``, the generator receives the ``REJECTED`` parent
        without reviewer attribution or reasons. Review text comes only from
        tenant-scoped feedback. The result joins the parent's lineage with the
        next revision number and a new Skill ID.

        Raises:
            SkillCreationDisabledError: If agent Skills are disabled.
            SkillLifecycleError: If the parent is not ``REJECTED``.
            SkillGenerationError: If the generator returns no valid Skill.
        """
        async with (
            self._lifecycle.operation(),
            self._evidence_run("generate_skill", request) as evidence,
        ):
            self._require_agent_creation()
            await self._ensure_loaded()
            generator, parent, feedback = request.generator, None, ()
            if request.parent_skill_id is not None:
                parent = await self._registry.get(SkillRef(skill_id=request.parent_skill_id))
                if parent.lifecycle.state is not SkillLifecycleState.REJECTED:
                    raise SkillLifecycleError("only a REJECTED Skill can be revised")
                feedback = await self._rejections(parent, request)
                parent = parent.replace(
                    lifecycle=parent.lifecycle.replace(reason=None),
                    governance=parent.governance.replace(reviewer=None, reason=None),
                )
            candidate = await generator.generate(
                SkillGenerationRequest(
                    input=request.input,
                    parent=parent,
                    feedback=feedback,
                    execution_context=request.execution_context,
                )
            )
            if not isinstance(candidate, Skill):
                raise SkillGenerationError(f"{type(generator).__name__} did not return a Skill")
            try:
                # A generator may build models with model_construct; validate everything.
                candidate = Skill.model_validate(candidate)
                candidate = candidate.replace(
                    skill_id=new_skill_id(),
                    revision=parent.revision + 1 if parent is not None else 1,
                    provenance=candidate.provenance.replace(
                        origin=SkillOrigin.AGENT,
                        source=generator.name,
                        created_at=datetime.now(UTC),
                        parent_skill_ids=(parent.skill_id,) if parent is not None else (),
                    ),
                    lifecycle=SkillLifecycle(),
                    governance=SkillGovernance(),
                )
            except ValidationError as error:
                raise SkillGenerationError(
                    "generated Skill is invalid: " + _summarize(error)
                ) from None
            skill = await self._register(
                candidate,
                request.source_id,
                evidence,
                evidence_type=EvidenceType.MODEL_OUTPUT,
                facts={
                    "generator": candidate.provenance.source or "",
                    "parent_skill_id": request.parent_skill_id or "",
                    "feedback_count": len(feedback),
                },
            )
            await self._emit_registered(skill)
            return skill

    @public
    async def approve_skill(self, request: ApproveSkillRequest) -> Skill:
        """Record a human approval and activate a ``PENDING_APPROVAL`` Skill.

        The approval event is bound to the Skill ID, revision and content
        digest. It is submitted to feedback-manager and marked handled, the
        active revision is persisted, and only then is the event resolved; if
        resolving fails, the Skill returns to ``PENDING_APPROVAL``. Every step
        is resumable: a retry continues the open event of an identical
        decision instead of submitting another, and a retry with the same
        ``idempotency_key`` after success returns the approved Skill.

        Raises:
            SkillLifecycleError: If the Skill is not pending.
            SkillApprovalError: If feedback or persistence fails, or another
                manager decided the Skill first.
            SkillRollbackError: If a failed approval could not be undone.
        """
        return await self._decide(request, approve=True)

    @public
    async def reject_skill(self, request: RejectSkillRequest) -> Skill:
        """Record a human rejection and retain the ``REJECTED`` revision for audit.

        The ``feedback`` text is later passed to a `SkillGenerator` through
        `generate_skill` with ``parent_skill_id``. Retries resume a partial
        rejection the same way `approve_skill` does.

        Raises:
            SkillLifecycleError: If the Skill is not pending.
            SkillRejectionError: If feedback or persistence fails, or another
                manager decided the Skill first.
            SkillRollbackError: If a failed rejection could not be undone.
        """
        return await self._decide(request, approve=False)

    @public
    async def list_skills(self, request: SkillQuery) -> tuple[Skill, ...]:
        """Return registered revisions matching the lifecycle state and origin filters.

        ``SkillQuery()`` lists every revision; filter by
        ``SkillLifecycleState.PENDING_APPROVAL`` for the review queue.
        """
        async with self._lifecycle.operation():
            await self._ensure_loaded()
            return await self._registry.all(request)

    @public
    async def remove_skill(self, request: RemoveSkillRequest) -> None:
        """Delete a non-rejected revision from the catalog and its source.

        Raises:
            SkillNotFoundError: If the Skill does not exist.
            SkillLifecycleError: If the Skill is ``REJECTED``; rejections are kept for audit.
            SkillConflictError: If another manager changed the Skill meanwhile.
            SkillRollbackError: If a failed removal could not be undone.
        """
        async with self._lifecycle.operation(), self._evidence_run("remove_skill") as evidence:
            await self._ensure_loaded()
            async with self._mutation_lock:
                skill = await run_to_completion(
                    self._remove(SkillRef(skill_id=request.skill_id), evidence)
                )
            await self._emit(
                "skill.removed", skill_id=skill.skill_id, skill_name=skill.metadata.name
            )

    @public
    async def build_bundle(self, request: BuildBundleRequest) -> SkillBundle:
        """Resolve dependencies and MCP capabilities into a `SkillBundle`.

        Raises:
            SkillBundleError: If a root is not ``ACTIVE``, roots repeat, or two
                Skills define the same prompt key differently.
            SkillDependencyError: If a dependency cannot be resolved.
            CapabilityResolutionError: If a required capability is unavailable.
        """
        async with self._lifecycle.operation(), self._evidence_run("build_bundle") as evidence:
            await self._ensure_loaded()
            roots: list[Skill] = []
            for item in request.skills:
                root = (
                    await self._registry.get(SkillRef(skill_id=item.skill_id))
                    if isinstance(item, Skill)
                    else await self._lookup(_load_request(item))
                )
                if root.lifecycle.state is not SkillLifecycleState.ACTIVE:
                    raise SkillBundleError(
                        f"Skill {root.skill_id!r} is {root.lifecycle.state.value}, not ACTIVE"
                    )
                if any(root.skill_id == seen.skill_id for seen in roots):
                    raise SkillBundleError(f"Skill {root.skill_id!r} is listed twice")
                roots.append(root)
            catalog = await self._registry.all(_ACTIVE)
            resolved = _resolve(roots, catalog, self._config.dependency_max_steps)
            prompts: dict[str, str] = {}
            for skill in resolved:
                for key, value in skill.prompts.items():
                    if prompts.setdefault(key, value) != value:
                        raise SkillBundleError(f"Skills define prompt {key!r} differently")
            capabilities = await self._resolve_capabilities(resolved)
            bundle = SkillBundle(
                skills=resolved,
                instructions=tuple(line for skill in resolved for line in skill.instructions),
                dependency_order=tuple(skill.skill_id for skill in resolved),
                dependencies=tuple(dep for skill in resolved for dep in skill.dependencies),
                capabilities=capabilities,
                resources=tuple(res for skill in resolved for res in skill.resources),
                prompts=prompts,
                provenance=tuple(skill.provenance for skill in resolved),
                metadata={
                    **request.metadata,
                    "root_skill_ids": ",".join(skill.skill_id for skill in roots),
                },
            )
            await evidence.record(
                evidence_type=EvidenceType.RULE,
                decision_type=DecisionType.CUSTOM,
                summary=f"resolved {len(resolved)} Skills from {len(roots)} roots",
                metadata={
                    "root_skill_ids": ",".join(skill.skill_id for skill in roots),
                    "dependency_order": ",".join(bundle.dependency_order),
                    "skill_revisions": ",".join(
                        f"{skill.skill_id}@{skill.revision}" for skill in resolved
                    ),
                    "capabilities": ",".join(sorted(capabilities)),
                },
            )
            await self._emit(
                "skill.bundle.built",
                root_count=len(roots),
                skill_count=len(bundle.skills),
                capability_count=len(bundle.capabilities),
            )
            return bundle

    @public
    async def refresh(self, request: RefreshRequest) -> RefreshResult | None:
        """Run the refresh engine, if any, then reload every Skill source.

        ``request`` is passed to `RefreshEngine.refresh`; without a refresh
        engine only the sources are reloaded. Healthy sources are committed
        even when another source fails.

        Returns:
            The refresh-engine result, or None without a refresh engine.

        Raises:
            SkillSourceError: If the refresh engine fails or any source fails.
        """
        async with self._lifecycle.operation(), self._evidence_run("refresh"):
            result: RefreshResult | None = None
            engine = self._setup.refresh_engine
            if engine is not None:
                try:
                    result = await engine.refresh(request)
                except RefreshError as error:
                    raise SkillSourceError("refresh-engine refresh failed") from error
                if result.status is RefreshStatus.FAILED:
                    raise SkillSourceError("refresh-engine reported a failed Skill refresh")
            async with self._mutation_lock:
                failed = await self._load_sources()
                self._loaded = True
            await self._reindex_if_needed()
            self._capability_epoch += 1
            self._capabilities.clear()
            await self._emit(
                "skill.refresh.completed",
                source_count=len(self._sources),
                external_engine=engine is not None,
                source_error_count=len(failed),
            )
            if failed:
                raise SkillSourceError(
                    "one or more Skill sources failed; healthy sources were retained: "
                    + ", ".join(sorted(failed))
                )
            return result

    @public
    async def schedule_refresh(self, request: ScheduleRefreshRequest) -> AsyncScheduler:
        """Start a refresh-engine `AsyncScheduler` that calls `refresh` every ``interval`` seconds.

        Each scheduled refresh sends a ``SCHEDULED`` `RefreshRequest` with the
        request's ``mode`` and ``metadata``. The manager owns the scheduler and
        stops it in `aclose`.

        Raises:
            SkillGovernanceError: If a scheduler is already running.
            SkillManagerClosedError: If the manager is closing.
        """
        async with self._lifecycle.operation(), self._scheduler_lock:
            if self._scheduler is not None:
                raise SkillGovernanceError("a scheduled refresh is already running")
            metadata = thaw(request.metadata)

            async def scheduled_refresh() -> None:
                await self.refresh(
                    RefreshRequest(
                        mode=request.mode, trigger=TriggerSource.SCHEDULED, metadata=metadata
                    )
                )

            scheduler = AsyncScheduler(
                SchedulerConfig(
                    callback=scheduled_refresh,
                    interval=request.interval,
                    events=request.events,
                    run_immediately=request.run_immediately,
                )
            )
            await scheduler.start()
            self._scheduler = scheduler
            return scheduler

    @public
    async def aclose(self) -> None:
        """Stop new work, wait for running operations, and release owned resources.

        New operations raise `SkillManagerClosedError` from the moment closing
        starts. Once running operations finish, the owned scheduler is
        stopped, then the discovery provider, feedback manager, registry and
        AGXAI runtime the manager created are closed; injected collaborators
        stay open for their owner. Every resource is attempted even when
        another fails. Concurrent calls share one cleanup, and a cancelled
        caller is released only once it has finished. After a failure, calling
        `aclose` again retries only the resources that are still open; after
        success it does nothing.

        Raises:
            ExceptionGroup: Of every failure while closing, sanitized like
                operation errors.
        """
        await self._lifecycle.close(self._release)

    async def _release(self) -> None:
        failures: list[Exception] = []
        cancelled = False

        async def attempt(close: Callable[[], Awaitable[None]]) -> bool:
            nonlocal cancelled
            try:
                await close()
            except asyncio.CancelledError:
                # Every resource is still attempted; a cancellation of this
                # cleanup is delivered once they all have been.
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    cancelled = True
                else:
                    failures.append(SkillManagerError("releasing a resource was cancelled"))
                return False
            except Exception as error:
                failures.append(error)
                return False
            return True

        async with self._scheduler_lock:
            if self._scheduler is not None and await attempt(self._scheduler.stop):
                self._scheduler = None
        for close in tuple(self._unreleased):
            if await attempt(close):
                self._unreleased.remove(close)
        group = (
            ExceptionGroup("SkillManager could not release every resource", failures)
            if failures
            else None
        )
        if cancelled:
            raise asyncio.CancelledError from group
        if group is not None:
            raise group

    def _evidence_run(
        self, operation: str, request: _Scoped | None = None
    ) -> AbstractAsyncContextManager[Recorder]:
        context = None if request is None else request.execution_context
        return evidence_run(self._xai, operation, context, self._evidence_ledger)

    async def _lookup(self, request: LoadSkillRequest) -> Skill:
        key = request.name_or_skill_id
        try:
            if key.startswith("sk_"):
                return await self._registry.get(SkillRef(skill_id=key))
            return await self._registry.by_name(SkillLookup(name=key, version=request.version))
        except SkillNotFoundError:
            if self._source_errors:
                raise SkillSourceError(
                    "Skill sources could not all be read; see manager.source_errors"
                ) from None
            raise

    async def _find(self, skill_id: str) -> Skill | None:
        try:
            return await self._registry.get(SkillRef(skill_id=skill_id))
        except SkillNotFoundError:
            return None

    async def _register(
        self,
        skill: Skill,
        source_id: str | None,
        evidence: Recorder,
        *,
        evidence_type: EvidenceType,
        facts: Mapping[str, EvidenceValue],
    ) -> Skill:
        skill = await self._validate(skill)
        async with self._mutation_lock:
            skill = await self._govern(skill, strict=True)
            source = self._target_source(skill.skill_id, source_id)
            await evidence.record(
                evidence_type=evidence_type,
                decision_type=DecisionType.CUSTOM,
                summary=(
                    f"register {skill.provenance.origin.value} Skill {skill.metadata.name}"
                    f" {skill.metadata.version} as {skill.lifecycle.state.value}"
                ),
                metadata={
                    **_facts(skill),
                    **facts,
                    "source_id": "" if source is None else self._source_id_of(source),
                },
            )
            await run_to_completion(self._write(skill, source))
        logger.info(
            "skill_registered",
            extra={"skill_id": skill.skill_id, "state": skill.lifecycle.state.value},
        )
        return skill

    async def _emit_registered(self, skill: Skill) -> None:
        await self._emit(
            "skill.registered",
            skill_id=skill.skill_id,
            skill_name=skill.metadata.name,
            skill_version=skill.metadata.version,
            lifecycle_state=skill.lifecycle.state.value,
            origin=skill.provenance.origin.value,
            persisted=skill.skill_id in self._owner,
        )

    async def _validate(self, skill: Skill) -> Skill:
        validator = self._setup.validator
        if validator is None:
            return skill
        result = await validator.validate(skill)
        if not isinstance(result, Skill):
            raise SkillValidationError("the Skill validator did not return a Skill")
        try:
            result = Skill.model_validate(result)
        except ValidationError as error:
            raise SkillValidationError(
                "the Skill validator returned an invalid Skill: " + _summarize(error)
            ) from None
        if (
            result.skill_id,
            result.revision,
            result.lifecycle,
            result.governance,
            result.provenance.origin,
        ) != (
            skill.skill_id,
            skill.revision,
            skill.lifecycle,
            skill.governance,
            skill.provenance.origin,
        ):
            raise SkillValidationError(
                "a Skill validator may not change the ID, revision, lifecycle, governance or origin"
            )
        return result

    async def _govern(self, skill: Skill, *, strict: bool) -> Skill:
        """Apply the approval policy; ``strict`` rejects what a reload would repair."""
        if skill.provenance.origin is SkillOrigin.AGENT:
            self._require_agent_creation()
        state, governance = skill.lifecycle.state, skill.governance
        if state is SkillLifecycleState.REJECTED:
            if strict:
                raise SkillLifecycleError("REJECTED revisions are recorded only by reject_skill")
            await self._verify_rejection(skill)
            return skill
        approved = governance.approval_event_id is not None and await self._approval_is_recorded(
            skill
        )
        if governance.approval_event_id is not None and not approved:
            if strict:
                raise SkillGovernanceError("the approval event does not cover this Skill revision")
            skill = skill.replace(
                governance=SkillGovernance(), lifecycle=skill.lifecycle.replace(reason=None)
            )
        if (
            state is SkillLifecycleState.ACTIVE
            and not approved
            and skill.provenance.origin is SkillOrigin.AGENT
            and self._config.require_human_approval
        ):
            return skill.replace(
                lifecycle=SkillLifecycle(state=_PENDING), governance=SkillGovernance()
            )
        return skill

    async def _approval_is_recorded(self, skill: Skill) -> bool:
        """Check that the resolved approval covers the revision and its review attribution."""
        event, _ = await self._evidence(skill.governance.approval_event_id or "", "approval")
        return (
            event is not None
            and _covers(event, skill, approve=True, statuses=_RESOLVED)
            and event.payload.get("reviewer") == skill.governance.reviewer
            and event.payload.get("feedback") == skill.governance.reason == skill.lifecycle.reason
        )

    async def _verify_rejection(self, skill: Skill) -> None:
        """Check that a loaded ``REJECTED`` revision carries real rejection evidence.

        Raises:
            SkillGovernanceError: If the event does not record a human rejection
                of exactly this revision, or is missing or unreadable while
                ``retain_unverified_rejections`` is off.
        """
        event_id = skill.governance.rejection_event_id or ""
        event, unavailable = await self._evidence(
            event_id, "rejection", retain_unavailable=self._config.retain_unverified_rejections
        )
        if event is not None:
            if not _covers(event, skill, approve=False, statuses=_REJECTED) or (
                event.payload.get("reviewer") != skill.governance.reviewer
            ):
                raise SkillGovernanceError("the rejection event does not cover this Skill revision")
            return
        if not self._config.retain_unverified_rejections:
            raise SkillGovernanceError("the rejection event of this Skill is not recorded")
        reason = "unavailable" if unavailable else "missing"
        logger.warning(
            "skill_rejection_unverified", extra={"skill_id": skill.skill_id, "reason": reason}
        )
        await self._emit(
            "skill.rejection.unverified",
            skill_id=skill.skill_id,
            feedback_id=event_id,
            reason=reason,
        )

    async def _evidence(
        self, event_id: str, kind: str, *, retain_unavailable: bool = False
    ) -> tuple[FeedbackEvent | None, bool]:
        """Return verified event data and whether the store was unavailable."""
        try:
            request = FeedbackIdRequest(feedback_id=UUID(event_id))
            found = await self._feedback.get(request)
        except Exception as error:
            if retain_unavailable:
                return None, True
            raise SkillGovernanceError(f"{kind} evidence could not be verified") from error
        if found is None:
            return None, False
        event = _checked_feedback(found, SkillGovernanceError)
        if event.feedback_id != request.feedback_id:
            raise SkillGovernanceError(f"{kind} evidence did not match the recorded event ID")
        return event, False

    def _target_source(self, skill_id: str, source_id: str | None) -> SkillSource | None:
        owner = self._owner.get(skill_id)
        if owner is not None:
            if source_id is not None and source_id != owner:
                raise SkillConflictError(f"Skill {skill_id!r} belongs to source {owner!r}")
            return self._source_by_id[owner]
        if source_id is None:
            return self._sources[0] if self._sources else None
        try:
            return self._source_by_id[source_id]
        except KeyError:
            raise SkillSourceError(f"unknown Skill source {source_id!r}") from None

    # Mutations write the source document first and the registry second, each
    # under its own lock or transaction; neither lock is held across the other
    # store. A failure restores the exact previous document, and a registry
    # write whose outcome is unknown is re-read: if it was applied, the
    # mutation completes instead of rolling back.

    async def _write(self, skill: Skill, source: SkillSource | None) -> None:
        await self._registry.check_put(skill)
        previous = await self._find(skill.skill_id)
        if source is None:
            deferred = await self._registry_step(
                self._registry.put(skill), skill.skill_id, skill, previous
            )
            self._mark_index_dirty()
            if deferred is not None:
                raise deferred
            return
        current = await self._current_document(source, skill.skill_id, previous)
        change = self._save_request(skill, current)
        await _change_document(source, change, current)
        try:
            deferred = await self._registry_step(
                self._registry.put(skill), skill.skill_id, skill, previous
            )
        except SkillRollbackError:
            raise
        except (Exception, asyncio.CancelledError) as error:
            await _undo(error, _restore_document(source, skill.skill_id, current, change.document))
            raise
        self._owner[skill.skill_id] = self._source_id_of(source)
        self._fingerprints[skill.skill_id] = _fingerprint(change.document)
        self._mark_index_dirty()
        if deferred is not None:
            raise deferred

    async def _transition(self, previous: Skill, current: Skill) -> asyncio.CancelledError | None:
        """Compare-and-swap the lifecycle in the registry, then persist it to the source.

        Returns:
            The cancellation raised by an applied registry write, which the
            caller delivers once its own steps are complete, or None.
        """
        skill_id = current.skill_id
        source = self._source_by_id.get(self._owner.get(skill_id, ""))
        document: str | None = None
        change: SaveSkillDocumentRequest | None = None
        if source is not None:
            document = await self._current_document(source, skill_id, previous)
            change = self._save_request(current, document)
        deferred = await self._registry_step(
            self._registry.replace_lifecycle(
                LifecycleTransition(previous=previous, current=current)
            ),
            skill_id,
            current,
            previous,
        )
        self._mark_index_dirty()
        if source is not None and change is not None:
            try:
                await _change_document(source, change, document)
            except (Exception, asyncio.CancelledError) as error:
                await _undo(
                    error,
                    self._registry.replace_lifecycle(
                        LifecycleTransition(previous=current, current=previous)
                    ),
                )
                raise
            self._fingerprints[skill_id] = _fingerprint(change.document)
        return deferred

    async def _remove(self, ref: SkillRef, evidence: Recorder) -> Skill:
        skill = await self._registry.get(ref)
        if skill.lifecycle.state is SkillLifecycleState.REJECTED:
            raise SkillLifecycleError("rejected revisions are retained for auditability")
        await evidence.record(
            evidence_type=EvidenceType.STATE,
            decision_type=DecisionType.CUSTOM,
            summary=f"remove Skill {skill.metadata.name} {skill.metadata.version}",
            metadata={**_facts(skill), "source_id": self._owner.get(skill.skill_id, "")},
        )
        source = self._source_by_id.get(self._owner.get(skill.skill_id, ""))
        # The owning source and the exact document deleted from it, if any.
        stored: tuple[SkillSource, str] | None = None
        if source is not None:
            document = await self._current_document(source, skill.skill_id, skill)
            stored = None if document is None else (source, document)
        if stored is not None:
            await _change_document(
                stored[0],
                DeleteSkillDocumentRequest(skill_id=skill.skill_id, expected=stored[1]),
                stored[1],
            )
        try:
            deferred = await self._registry_step(
                self._registry.remove(skill), skill.skill_id, None, skill
            )
        except SkillRollbackError:
            raise
        except (Exception, asyncio.CancelledError) as error:
            if stored is not None:
                await _undo(error, _restore_document(stored[0], skill.skill_id, stored[1], None))
            raise
        self._owner.pop(skill.skill_id, None)
        self._fingerprints.pop(skill.skill_id, None)
        self._mark_index_dirty()
        if deferred is not None:
            raise deferred
        return skill

    async def _current_document(
        self, source: SkillSource, skill_id: str, stored: Skill | None
    ) -> str | None:
        """Return the stored document if this manager may replace it.

        It may when it is the document this manager last read or wrote, or the
        serialization of the registry revision ``stored``, which a manager
        sharing the registry wrote.

        Raises:
            SkillConflictError: If the document changed or disappeared outside
                the managers sharing the registry; `refresh` reloads it.
        """
        document = await source.read(SkillRef(skill_id=skill_id))
        if document is not None and not isinstance(document, str):
            raise SkillSourceError("the source returned a document that is not text")
        known = self._fingerprints.get(skill_id)
        if document is None:
            if known is None:
                return None
            raise SkillConflictError(
                f"the document of Skill {skill_id!r} was removed outside this manager; call refresh"
            )
        if _fingerprint(document) == known or (
            stored is not None and document == dump_skill_yaml(stored)
        ):
            return document
        raise SkillConflictError(
            f"the document of Skill {skill_id!r} changed outside this manager; call refresh"
        )

    def _save_request(self, skill: Skill, current: str | None) -> SaveSkillDocumentRequest:
        request = SaveSkillDocumentRequest(
            skill_id=skill.skill_id,
            document=dump_skill_yaml(skill),
            expected=current,
        )
        # A document the manager could not load again is never written.
        SourceLimits(max_document_bytes=self._config.max_document_bytes).check_size(request)
        return request

    async def _registry_step(
        self,
        step: Awaitable[None],
        skill_id: str,
        applied: Skill | None,
        previous: Skill | None,
    ) -> asyncio.CancelledError | None:
        """Await a registry write; when it fails, re-read the registry to learn its outcome.

        The stored revision decides: ``applied`` means the write committed
        despite the error and the mutation completes; ``previous`` means it
        was not applied and the error is raised for the caller to compensate;
        anything else means another writer changed the Skill meanwhile.

        Returns:
            The cancellation raised by an applied write, delivered once the
            mutation is complete, or None.

        Raises:
            SkillConflictError: If another writer changed the Skill meanwhile.
            SkillRollbackError: If the outcome of a failed write cannot be read.
        """
        try:
            await step
        except (Exception, asyncio.CancelledError) as error:
            # Whatever the outcome, the discovery index may no longer match the registry.
            self._mark_index_dirty()
            try:
                stored = await self._find(skill_id)
            except Exception as failure:
                raise _rollback_error(error, failure) from None
            if stored != applied:
                if stored != previous:
                    raise SkillConflictError(
                        f"Skill {skill_id!r} changed concurrently while its registry write failed"
                    ) from error
                raise
            logger.warning(
                "skill_registry_write_applied_despite_error",
                extra={"skill_id": skill_id, "error_type": type(error).__name__},
            )
            return error if isinstance(error, asyncio.CancelledError) else None
        return None

    async def _decide(
        self, request: ApproveSkillRequest | RejectSkillRequest, *, approve: bool
    ) -> Skill:
        operation = "approve_skill" if approve else "reject_skill"
        async with self._lifecycle.operation(), self._evidence_run(operation, request) as evidence:
            await self._ensure_loaded()
            async with self._mutation_lock:
                updated, replayed = await run_to_completion(
                    self._decide_locked(request, evidence, approve=approve)
                )
            if replayed:
                return updated
            decision = "approved" if approve else "rejected"
            logger.info(
                "skill_reviewed", extra={"skill_id": updated.skill_id, "decision": decision}
            )
            await self._emit(
                f"skill.{decision}",
                skill_id=updated.skill_id,
                skill_name=updated.metadata.name,
                skill_version=updated.metadata.version,
            )
            return updated

    async def _decide_locked(
        self,
        request: ApproveSkillRequest | RejectSkillRequest,
        evidence: Recorder,
        *,
        approve: bool,
    ) -> tuple[Skill, bool]:
        """Record a decision; every step is resumable, so a retry completes a partial one.

        Returns:
            The decided Skill, and whether the call replayed a decision that
            was already complete.
        """
        failure = SkillApprovalError if approve else SkillRejectionError
        decision = "approved" if approve else "rejected"
        skill = await self._registry.get(SkillRef(skill_id=request.skill_id))
        if skill.lifecycle.state is not _PENDING:
            event_id = await self._replayed(request, skill, approve=approve)
            if event_id is None:
                raise SkillLifecycleError(f"only a PENDING_APPROVAL Skill can be {decision}")
            await evidence.record(
                evidence_type=EvidenceType.STATE,
                decision_type=DecisionType.CUSTOM,
                summary=f"replayed the recorded decision: Skill {skill.metadata.name} {decision}",
                metadata={**_facts(skill), "feedback_id": event_id, "replayed": True},
            )
            return skill, True
        if approve and skill.provenance.origin is SkillOrigin.AGENT:
            self._require_agent_creation()
        try:
            event = await self._decision_event(request, skill, approve=approve)
            handle = FeedbackIdRequest(feedback_id=event.feedback_id)
            if event.status is FeedbackStatus.RECEIVED:
                await self._feedback.acknowledge(handle)
            if event.status in {FeedbackStatus.RECEIVED, FeedbackStatus.ACKNOWLEDGED}:
                await self._feedback.mark_handled(handle)
        except SkillManagerError:
            raise
        except Exception as error:
            raise failure(f"{decision} feedback failed for Skill {skill.skill_id!r}") from error
        event_id = str(event.feedback_id)
        # The stored event is the record of the decision, also when it is resumed.
        reviewer, reason = _text(event.payload, "reviewer"), _text(event.payload, "feedback")
        updated = skill.replace(
            lifecycle=SkillLifecycle(
                state=SkillLifecycleState.ACTIVE if approve else SkillLifecycleState.REJECTED,
                reason=reason,
            ),
            governance=SkillGovernance(
                approval_event_id=event_id if approve else None,
                rejection_event_id=None if approve else event_id,
                reviewer=reviewer,
                reason=reason,
            ),
        )
        closed = event.status is _CLOSED[approve]
        await evidence.record(
            evidence_type=EvidenceType.POLICY,
            decision_type=DecisionType.APPROVAL if approve else DecisionType.REJECTION,
            summary=(
                f"human reviewer {decision} Skill {skill.metadata.name} {skill.metadata.version}"
            ),
            metadata={
                **_facts(updated),
                "feedback_id": event_id,
                "reviewer": reviewer or "",
                "resumed_event": event.status is not FeedbackStatus.RECEIVED,
            },
        )
        try:
            deferred = await self._transition(skill, updated)
        except SkillRollbackError:
            raise
        except Exception as error:
            if not closed:
                await self._abandon_if_superseded(error, skill, event.feedback_id)
            raise failure(f"Skill {skill.skill_id!r} could not be {decision}") from error
        if not closed:
            await self._close_decision(event, updated, skill, approve=approve)
        if deferred is not None:
            raise deferred
        return updated, False

    async def _close_decision(
        self, event: FeedbackEvent, updated: Skill, skill: Skill, *, approve: bool
    ) -> None:
        """Resolve or reject the decision event; on failure, make the Skill pending again."""
        failure = SkillApprovalError if approve else SkillRejectionError
        decision = "approved" if approve else "rejected"
        reason = updated.lifecycle.reason
        try:
            if approve:
                await self._feedback.resolve(
                    CloseFeedbackRequest(
                        feedback_id=event.feedback_id, resolution={"decision": decision}
                    )
                )
            else:
                await self._feedback.reject(
                    CloseFeedbackRequest(feedback_id=event.feedback_id, reason=reason)
                )
        except (Exception, asyncio.CancelledError) as error:
            await _undo(error, self._transition(updated, skill))
            if isinstance(error, asyncio.CancelledError):
                raise
            raise failure(
                f"{decision} feedback for Skill {skill.skill_id!r} was not closed;"
                " the Skill is PENDING_APPROVAL again and a retry resumes the decision"
            ) from error

    async def _decision_event(
        self, request: ApproveSkillRequest | RejectSkillRequest, skill: Skill, *, approve: bool
    ) -> FeedbackEvent:
        """Return the event recording this decision, reusing one a failed attempt left behind.

        Without an idempotency key, the newest events of this tenant on the
        Skill are searched for the identical decision on exactly this
        revision and content: a closed one, whose decision was recorded but
        whose Skill change was rolled back, is preferred to an open one, so a
        decision is never recorded twice. Otherwise a new event is submitted;
        with a key, feedback-manager returns the event the key already names.
        """
        scope = _tenant_scope(request)
        decision = "approved" if approve else "rejected"
        reason = request.reason if isinstance(request, ApproveSkillRequest) else request.feedback
        payload = {"decision": decision, "feedback": reason, "reviewer": request.reviewer}
        category = FeedbackCategory.APPROVAL if approve else FeedbackCategory.REJECTION
        failure = SkillApprovalError if approve else SkillRejectionError
        statuses = _OPEN | {_CLOSED[approve]}
        if request.idempotency_key is None:
            events = await self._feedback.query(
                FeedbackQuery(
                    category=category,
                    target_type=_SKILL_TARGET,
                    target_id=skill.skill_id,
                    newest_first=True,
                    limit=_DECISION_EVENT_LIMIT,
                    **scope,
                )
            )
            matches = [
                event
                for event in (_checked_feedback(item, failure) for item in events)
                if _tenant_of(event) == scope["tenant_id"]
                and _covers(event, skill, approve=approve, statuses=statuses)
                and all(event.payload.get(key) == value for key, value in payload.items())
            ]
            closed = [event for event in matches if event.status is _CLOSED[approve]]
            if closed or matches:
                return (closed or matches)[0]
        submitted = await self._feedback.submit(
            SubmitFeedbackRequest(
                source=FeedbackSource.HUMAN,
                category=category,
                target=FeedbackTarget(type=_SKILL_TARGET, id=skill.skill_id),
                payload=payload,
                # Authoritative fields are written last so caller metadata cannot override them.
                metadata={
                    **thaw(request.metadata),
                    "skill_id": skill.skill_id,
                    "skill_revision": skill.revision,
                    "content_digest": skill.content_digest,
                },
                execution_context=request.execution_context,
                idempotency_key=request.idempotency_key,
            )
        )
        event = _checked_feedback(submitted, failure)
        _check_decision_tenant(event, scope["tenant_id"], failure)
        if event.idempotency_key != request.idempotency_key or not _covers(
            event, skill, approve=approve, statuses=statuses
        ):
            raise failure(
                f"the idempotency key of this {'approval' if approve else 'rejection'} belongs"
                " to another or a closed feedback event; use a new key"
            )
        return event

    async def _replayed(
        self, request: ApproveSkillRequest | RejectSkillRequest, skill: Skill, *, approve: bool
    ) -> str | None:
        """Return the recorded event ID if ``request`` repeats the decision that produced it."""
        governance = skill.governance
        recorded = governance.approval_event_id if approve else governance.rejection_event_id
        if request.idempotency_key is None or recorded is None:
            return None
        scope = _tenant_scope(request)
        failure = SkillApprovalError if approve else SkillRejectionError
        try:
            events = await self._feedback.query(
                FeedbackQuery(idempotency_key=request.idempotency_key, limit=1, **scope)
            )
        except Exception as error:
            raise failure("the decision could not be checked for a replay") from error
        if not events:
            return None
        event = _checked_feedback(events[0], failure)
        _check_decision_tenant(event, scope["tenant_id"], failure)
        if event.idempotency_key != request.idempotency_key:
            return None
        return recorded if str(event.feedback_id) == recorded else None

    async def _abandon_if_superseded(
        self, error: Exception, skill: Skill, feedback_id: UUID
    ) -> None:
        """Cancel an open decision event once its pending revision is gone for good.

        While the revision is still pending, the event stays open so a retry
        resumes it. When the registry cannot be read, the event also stays
        open: the decision may still apply, and the caller receives ``error``.
        """
        try:
            stored = await self._find(skill.skill_id)
        except Exception:
            logger.warning("skill_decision_left_open", extra={"skill_id": skill.skill_id})
            return
        if stored == skill or (
            stored is not None
            and str(feedback_id)
            in {stored.governance.approval_event_id, stored.governance.rejection_event_id}
        ):
            return
        await _undo(
            error,
            self._feedback.cancel(
                CloseFeedbackRequest(
                    feedback_id=feedback_id,
                    reason="the Skill revision changed before the decision was applied",
                )
            ),
        )

    async def _rejections(
        self, parent: Skill, request: GenerateSkillRequest
    ) -> tuple[SkillFeedback, ...]:
        """Return the newest rejections of ``parent`` recorded in the request's tenant.

        FeedbackManager applies the query before the limit. Recheck its
        predicates before forwarding any event to the generator.
        """
        limit = self._config.feedback_context_limit
        if limit == 0:
            return ()
        scope = _tenant_scope(request)
        events: Sequence[FeedbackEvent] = await self._feedback.query(
            FeedbackQuery(
                source=FeedbackSource.HUMAN,
                category=FeedbackCategory.REJECTION,
                target_type=_SKILL_TARGET,
                target_id=parent.skill_id,
                status=FeedbackStatus.REJECTED,
                newest_first=True,
                limit=limit,
                **scope,
            )
        )
        feedback: list[SkillFeedback] = []
        for item in events:
            try:
                event = _checked_feedback(item, SkillGenerationError)
                if _tenant_of(event) != scope["tenant_id"] or not _matches_review(
                    event, parent.skill_id, category=FeedbackCategory.REJECTION, statuses=_REJECTED
                ):
                    continue
                feedback.append(
                    SkillFeedback(
                        feedback_id=str(event.feedback_id),
                        payload=event.payload,
                        metadata=event.metadata,
                        created_at=event.created_at,
                    )
                )
            except (SkillGenerationError, ValidationError):
                logger.warning(
                    "skill_rejection_feedback_invalid", extra={"skill_id": parent.skill_id}
                )
            if len(feedback) == limit:
                break
        return tuple(feedback)

    async def _resolve_capabilities(
        self, skills: Sequence[Skill]
    ) -> dict[str, tuple[Capability, ...]]:
        names = sorted({capability.name for skill in skills for capability in skill.capabilities})
        if not names:
            return {}
        runtime, config = self._setup.mcp_runtime, self._config
        if runtime is None:
            raise CapabilityResolutionError(
                "Skills require MCP capabilities but no MCPRuntime was configured"
            )
        limit = asyncio.Semaphore(config.capability_concurrency)

        async def resolve(name: str) -> Capability:
            cached = self._capabilities.get(name)
            if cached is not None:
                self._capabilities.move_to_end(name)
                return cached
            epoch = self._capability_epoch
            async with limit:
                try:
                    candidates = await runtime.retrieve(
                        RetrieveRequest(
                            query=name,
                            type=config.capability_type,
                            server_id=config.capability_server_id,
                            limit=config.capability_candidate_limit,
                            where=config.capability_filter,
                            include_unhealthy=config.include_unhealthy_capabilities,
                        )
                    )
                except MCPCapabilityRouterError as error:
                    raise CapabilityResolutionError(
                        f"MCP capability discovery failed for {name!r}"
                    ) from error
            # The router returns candidates best-first; keep its ranking.
            selected = next(
                (item for item in candidates if name in {item.name, item.capability_id}), None
            )
            if selected is None:
                raise CapabilityResolutionError(f"required capability {name!r} was not found")
            if epoch == self._capability_epoch and config.capability_cache_size:
                self._capabilities[name] = selected
                while len(self._capabilities) > config.capability_cache_size:
                    self._capabilities.popitem(last=False)
            return selected

        try:
            async with asyncio.TaskGroup() as group:
                tasks = {name: group.create_task(resolve(name)) for name in names}
        except ExceptionGroup as errors:
            raise errors.exceptions[0] from None
        return {name: (task.result(),) for name, task in tasks.items()}

    async def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        async with self._mutation_lock:
            if not self._loaded:
                await self._load_sources()
                self._loaded = True

    async def _load_sources(self) -> set[str]:
        """Reload every source; one broken source never hides the Skills of the others.

        The documents read are recorded as evidence before the catalog
        changes; once every source is reconciled, the outcome of each source
        is recorded too: what was accepted, kept, removed and rejected, and
        why. If an outcome cannot be recorded, the load is not marked done
        and the next operation reloads and records it again.

        Returns:
            The public ``source_errors`` keys of the failures.
        """
        async with self._evidence_run("load_sources") as evidence:
            snapshots = await asyncio.gather(*(_snapshot(source) for source in self._sources))
            documents = sum(
                len(snapshot.documents) for snapshot in snapshots if not isinstance(snapshot, str)
            )
            await evidence.record(
                evidence_type=EvidenceType.STATE,
                decision_type=DecisionType.CUSTOM,
                summary=f"read {documents} documents from {len(self._sources)} sources",
                metadata={
                    "source_ids": ",".join(self._source_ids),
                    "document_count": documents,
                    "failed_source_count": sum(isinstance(snapshot, str) for snapshot in snapshots),
                },
            )
            failed: set[str] = set()
            outcomes: list[dict[str, EvidenceValue]] = []
            for source_id, snapshot in zip(self._source_ids, snapshots, strict=True):
                if isinstance(snapshot, str):
                    self._source_errors[source_id] = snapshot
                    logger.warning("skill_source_load_failed", extra={"source_id": source_id})
                    failed.add(source_id)
                    outcomes.append(
                        {"source_id": source_id, "outcome": "failed", "failure": snapshot}
                    )
                else:
                    public, outcome = await run_to_completion(
                        self._sync_source(source_id, snapshot)
                    )
                    failed |= public
                    outcomes.append(outcome)
            for outcome in outcomes:
                await evidence.record(
                    evidence_type=EvidenceType.STATE,
                    decision_type=DecisionType.CUSTOM,
                    summary=f"source {outcome['source_id']} {outcome['outcome']}",
                    metadata=outcome,
                )
            return failed

    async def _sync_source(
        self, source_id: str, snapshot: SkillSourceSnapshot
    ) -> tuple[set[str], dict[str, EvidenceValue]]:
        """Reconcile the catalog with one source's documents.

        Returns:
            The public ``source_errors`` keys of its failures, and its outcome
            as evidence metadata.
        """
        trusted = source_id in self._trusted_sources
        prefix = source_id + ":"
        for key in [
            key for key in self._source_errors if key == source_id or key.startswith(prefix)
        ]:
            del self._source_errors[key]
        previous = self._documents.get(source_id, {})
        current: dict[str, str] = {}
        # Locators stay internal; only their public form is exposed.
        failures = {
            locator: reason if trusted else WITHHELD for locator, reason in snapshot.errors.items()
        }
        rejected = Counter({"unreadable": len(failures)})
        for locator, content in sorted(snapshot.documents.items()):
            try:
                skill = await self._ingest(source_id, content, claimed=set(current.values()))
            except Exception as error:
                failures[locator] = describe(error)
                rejected[_rejection(error)] += 1
                continue
            self._owner[skill.skill_id] = source_id
            self._fingerprints[skill.skill_id] = _fingerprint(content)
            current[locator] = skill.skill_id
        public: set[str] = set()
        for locator, reason in failures.items():
            key = prefix + (locator if trusted else public_locator(locator))
            self._source_errors[key] = reason
            public.add(key)
            logger.warning("invalid_skill_ignored", extra={"source_id": source_id})
            # Keep the last good revision of a document that is temporarily unreadable.
            if locator in previous and previous[locator] not in current.values():
                current[locator] = previous[locator]
                rejected["retained"] += 1
        removed = set(previous.values()) - set(current.values())
        for skill_id in removed:
            await self._drop(skill_id, source_id)
        self._documents[source_id] = current
        self._mark_index_dirty()
        accepted = len(current) - rejected["retained"]
        outcome: dict[str, EvidenceValue] = {
            "source_id": source_id,
            "outcome": "partial" if failures else "loaded",
            "document_count": len(snapshot.documents) + len(snapshot.errors),
            "accepted_count": accepted,
            "retained_count": rejected.pop("retained", 0),
            "removed_count": len(removed),
            **{f"{reason}_count": rejected[reason] for reason in _REJECTIONS},
            "catalog_digest": _catalog_digest(current.values()),
        }
        return public, outcome

    def _source_id_of(self, source: SkillSource) -> str:
        return next(source_id for source_id, known in self._source_by_id.items() if known is source)

    async def _ingest(self, source_id: str, content: str, *, claimed: set[str]) -> Skill:
        skill = await parse_skill_yaml(
            SkillYamlDocument(content=content, max_bytes=self._config.max_document_bytes)
        )
        owner = self._owner.get(skill.skill_id)
        if skill.skill_id in claimed or (owner is not None and owner != source_id):
            raise SkillConflictError(
                f"Skill {skill.skill_id!r} is already provided by source {owner or source_id!r}"
            )
        skill = await self._govern(await self._validate(skill), strict=False)
        existing = await self._find(skill.skill_id)
        if existing is None or existing.content_digest != skill.content_digest:
            await self._registry.put(skill)
            return skill
        if (existing.lifecycle.state, skill.lifecycle.state) in _ADVANCES:
            await self._registry.replace_lifecycle(
                LifecycleTransition(previous=existing, current=skill)
            )
            return skill
        # The stored revision is as far along as the document, or further.
        return existing

    async def _drop(self, skill_id: str, source_id: str) -> None:
        if self._owner.get(skill_id) != source_id:
            return
        skill = await self._find(skill_id)
        if skill is not None:
            await self._registry.remove(skill)
        del self._owner[skill_id]
        self._fingerprints.pop(skill_id, None)

    async def _reindex_if_needed(self) -> None:
        if not self._index_dirty:
            return
        async with self._reindex_lock:
            while self._index_dirty:
                version = self._catalog_version
                skills = await self._registry.all(_ACTIVE)
                await self._discovery.index(IndexSkillsRequest(skills=skills))
                if version == self._catalog_version:
                    self._index_dirty = False

    def _mark_index_dirty(self) -> None:
        self._catalog_version += 1
        self._index_dirty = True

    def _require_agent_creation(self) -> None:
        if not self._config.allow_agent_skill_creation:
            raise SkillCreationDisabledError("agent-generated Skill creation is disabled")

    async def _emit(self, name: str, **attributes: SkillObservabilityValue) -> None:
        try:
            await self._observability.emit(
                SkillObservabilityEvent(name=name, attributes=attributes)
            )
        except Exception as error:
            # Telemetry must never break a Skill operation.
            self._observability_errors.append(f"{name}: {type(error).__name__}")
            logger.warning(
                "skill_observability_failed",
                extra={"event_name": name, "error_type": type(error).__name__},
            )


_REJECTIONS = ("unreadable", "invalid", "conflict", "governance", "failed")


def _rejection(error: Exception) -> str:
    """Classify why a source document was not accepted, for evidence."""
    if isinstance(error, SkillConflictError):
        return "conflict"
    if isinstance(error, SkillValidationError):
        return "invalid"
    if isinstance(error, SkillGovernanceError | SkillCreationDisabledError | SkillLifecycleError):
        return "governance"
    return "failed"


def _catalog_digest(skill_ids: Iterable[str]) -> str:
    """Return a digest of the Skill IDs a source provides, without their content."""
    return sha256("\n".join(sorted(set(skill_ids))).encode()).hexdigest()


def _load_request(reference: str) -> LoadSkillRequest:
    try:
        return LoadSkillRequest(name_or_skill_id=reference)
    except ValidationError:
        raise SkillBundleError("bundle roots must be Skill IDs or Skill names") from None


def _covers(
    event: FeedbackEvent,
    skill: Skill,
    *,
    approve: bool,
    statuses: frozenset[FeedbackStatus],
) -> bool:
    """Return whether a feedback event records a human decision on exactly this revision."""
    category = FeedbackCategory.APPROVAL if approve else FeedbackCategory.REJECTION
    return (
        _matches_review(event, skill.skill_id, category=category, statuses=statuses)
        and event.payload.get("decision") == ("approved" if approve else "rejected")
        and event.metadata.get("skill_id") == skill.skill_id
        and event.metadata.get("skill_revision") == skill.revision
        and event.metadata.get("content_digest") == skill.content_digest
    )


def _matches_review(
    event: FeedbackEvent,
    skill_id: str,
    *,
    category: FeedbackCategory,
    statuses: frozenset[FeedbackStatus],
) -> bool:
    return (
        event.target.type == _SKILL_TARGET
        and event.target.id == skill_id
        and event.category == category
        and event.source == FeedbackSource.HUMAN
        and event.status in statuses
    )


def _fingerprint(document: str) -> str:
    """Return the SHA-256 digest of a document, remembered instead of the full text."""
    return sha256(document.encode()).hexdigest()


def _text(payload: Mapping[str, object], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) else None


def _tenant_of(value: FeedbackEvent | _Scoped) -> str | None:
    context = value.execution_context
    return None if context is None else context.tenant_id


def _checked_feedback(value: object, failure: type[SkillManagerError]) -> FeedbackEvent:
    """Revalidate the event and its nested target, context and provenance."""
    # Pydantic trusts existing instances; validate their fields rather than the instances.
    data = (
        {key: dict(item) if isinstance(item, BaseModel) else item for key, item in value}
        if isinstance(value, FeedbackEvent)
        else None
    )
    try:
        return FeedbackEvent.model_validate(data, strict=True)
    except ValidationError as error:
        raise failure("feedback manager returned an invalid feedback event") from error


def _check_decision_tenant(
    event: FeedbackEvent, tenant: str | None, failure: type[SkillManagerError]
) -> None:
    if _tenant_of(event) != tenant:
        raise failure("the decision feedback is outside the request's tenant scope")


def _facts(skill: Skill) -> dict[str, EvidenceValue]:
    """Return the identity of a Skill revision for evidence; never its content."""
    return {
        "skill_id": skill.skill_id,
        "skill_name": skill.metadata.name,
        "skill_version": skill.metadata.version,
        "skill_revision": skill.revision,
        "content_digest": skill.content_digest,
        "lifecycle_state": skill.lifecycle.state.value,
        "origin": skill.provenance.origin.value,
    }


class _TenantScope(TypedDict):
    tenant_id: str | None
    unscoped_only: bool


def _tenant_scope(request: _Scoped) -> _TenantScope:
    """Return the `FeedbackQuery` fields for an exact (possibly unscoped) tenant match."""
    tenant = _tenant_of(request)
    return {"tenant_id": tenant, "unscoped_only": tenant is None}


async def _snapshot(source: SkillSource) -> SkillSourceSnapshot | str:
    """Return the revalidated snapshot of a source, or the sanitized reason it failed."""
    try:
        return checked_snapshot(await source.load())
    except Exception as error:
        return describe(error)


async def _change_document(
    source: SkillSource,
    change: SaveSkillDocumentRequest | DeleteSkillDocumentRequest,
    previous: str | None,
) -> None:
    """Apply one source change; if it fails, restore ``previous`` exactly."""
    try:
        if isinstance(change, SaveSkillDocumentRequest):
            await source.save(change)
        else:
            await source.delete(change)
    except _REFUSED:
        # The source refused before writing anything.
        raise
    except (Exception, asyncio.CancelledError) as error:
        attempted = change.document if isinstance(change, SaveSkillDocumentRequest) else None
        await _undo(error, _restore_document(source, change.skill_id, previous, attempted))
        raise


async def _restore_document(
    source: SkillSource, skill_id: str, previous: str | None, attempted: str | None
) -> None:
    """Make the stored document ``previous`` again, whether or not ``attempted`` was applied.

    The restore is conditional on the stored document being ``attempted`` or
    already ``previous``, so it is idempotent and never overwrites a
    concurrent writer.
    """
    if previous is not None:
        await source.save(
            SaveSkillDocumentRequest(skill_id=skill_id, document=previous, expected=attempted)
        )
        return
    # Restoring an absent document only follows the creation of ``attempted``.
    assert attempted is not None
    await source.delete(DeleteSkillDocumentRequest(skill_id=skill_id, expected=attempted))


async def _undo(error: BaseException, compensation: Awaitable[object]) -> None:
    """Await ``compensation`` after ``error``; raise both when the compensation fails too."""
    try:
        await compensation
    except (Exception, asyncio.CancelledError) as failure:
        raise _rollback_error(error, failure) from None


def _rollback_error(*errors: BaseException) -> SkillRollbackError:
    """Group an operation failure with the failure that left it partially applied."""
    members: list[Exception] = []
    for error in errors:
        if isinstance(error, Exception):
            members.append(error)
        else:
            cancelled = SkillManagerError("the operation was cancelled before it completed")
            cancelled.__cause__ = error
            members.append(cancelled)
    return SkillRollbackError("an operation failed and could not be rolled back", members)


__all__ = ["SkillManager"]
