"""Async application facade for Skill lifecycle management."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any, Self
from uuid import UUID

from agxai import DecisionInput, DecisionType, EvidenceInput, EvidenceType
from feedback_manager import (
    CloseFeedbackRequest,
    FeedbackCategory,
    FeedbackEvent,
    FeedbackIdRequest,
    FeedbackManager,
    FeedbackManagerError,
    FeedbackQuery,
    FeedbackSource,
    FeedbackStatus,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)
from mcp_capability_router import Capability, MCPCapabilityRouterError, RetrieveRequest
from pydantic import ValidationError
from refresh_engine import (
    AsyncScheduler,
    RefreshError,
    RefreshRequest,
    RefreshResult,
    RefreshStatus,
    TriggerSource,
)

from skill_manager._async import run_to_completion
from skill_manager._frozen import thaw
from skill_manager._types import new_skill_id
from skill_manager._xai import record_decision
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
from skill_manager.validation import _summarize, parse_skill_yaml

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping, Sequence

    from skill_manager.sources import SkillSource, SkillSourceSnapshot

logger = logging.getLogger(__name__)
_SKILL_TARGET = FeedbackTargetType("skill")
_NO_FILTERS = SkillDiscoveryFilters()
_ACTIVE = SkillQuery(states=frozenset({SkillLifecycleState.ACTIVE}))
_PENDING = SkillLifecycleState.PENDING_APPROVAL
_RESOLVED = frozenset({FeedbackStatus.RESOLVED})
# A freshly submitted decision; a replayed idempotency key may return a later state.
_UNREVIEWED = frozenset({FeedbackStatus.CREATED, FeedbackStatus.RECEIVED})
# Lifecycle changes a reloaded document may apply to the stored revision.
_ADVANCES = frozenset(
    {
        (_PENDING, SkillLifecycleState.ACTIVE),
        (_PENDING, SkillLifecycleState.REJECTED),
    }
)


def _describe(error: Exception) -> str:
    """Return a caller-safe description: package messages are sanitized, others are not."""
    return str(error) if isinstance(error, SkillManagerError) else type(error).__name__


class SkillManager:
    """Manage the Skill lifecycle and hand resolved Skills to any agent framework.

    The manager validates, stores, discovers, governs and composes Skills. It
    never executes a Skill or runs an agent, so it works with LangGraph, CrewAI,
    Agno or plain Python alike. Every collaborator is an injected, fully built
    instance, so each downstream package keeps all of its own options, and
    every operation takes one validated request object.

    Mutations of one manager are serialized and run to completion even when
    the caller is cancelled: a change that reaches the source and the registry
    is either applied to both or rolled back. Registry writes are
    compare-and-swap operations, so managers in different processes sharing
    one registry never overwrite each other's decisions.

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
        self._source_by_id = {source.source_id: source for source in self._sources}
        self._registry = setup.registry if setup.registry is not None else InMemorySkillRegistry()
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
        # Defaults the manager created, closed by `aclose`, in closing order.
        self._owned = tuple(
            resource
            for resource, injected in (
                (self._discovery, setup.discovery),
                (self._feedback, setup.feedback_manager),
                (self._registry, setup.registry),
            )
            if injected is None
        )
        self._observability_errors: deque[str] = deque(maxlen=self._config.error_history_size)
        self._source_errors: dict[str, str] = {}
        self._owner: dict[str, str] = {}
        self._documents: dict[str, dict[str, str]] = {}
        self._mutation_lock = asyncio.Lock()
        self._reindex_lock = asyncio.Lock()
        self._scheduler_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._capabilities: OrderedDict[str, Capability] = OrderedDict()
        self._capability_epoch = 0
        self._catalog_version = 0
        self._index_dirty = True
        self._loaded = False
        self._scheduler: AsyncScheduler | None = None
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._closing = False
        self._closed = False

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
    def source_errors(self) -> Mapping[str, str]:
        """Return the latest sanitized per-source and per-document load errors.

        Keys are source IDs, or ``source_id:locator`` for a single document.
        """
        return MappingProxyType(dict(self._source_errors))

    @property
    def observability_errors(self) -> tuple[str, ...]:
        """Return recent sink and XAI failures as ``"<event>: <error type>"``.

        These failures never interrupt a Skill operation.
        """
        return tuple(self._observability_errors)

    async def load(self, request: LoadSkillRequest) -> Skill:
        """Return a Skill by immutable ID, or the active Skill with a name and optional version.

        Raises:
            SkillNotFoundError: If no Skill matches.
            SkillSourceError: If nothing matches and a source failed to load,
                so the Skill may exist in the unreadable source.
        """
        async with self._operation():
            await self._ensure_loaded()
            return await self._lookup(request)

    async def discover(self, request: DiscoverSkillsRequest) -> list[Skill]:
        """Return at most ``request.top_k`` active Skills ranked for ``request.query``.

        The provider's ranking is kept; results that are unknown to the
        catalog, inactive, filtered out or repeated are dropped, and the
        catalog's copy of each Skill is returned.

        Raises:
            SkillDiscoveryError: If the provider fails or returns a non-Skill.
        """
        async with self._operation():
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
            await self._emit(
                "skill.discovery.completed",
                query_length=len(request.query),
                requested_top_k=request.top_k,
                result_count=len(matches),
                filtered=request.filters != _NO_FILTERS,
            )
            return matches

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
        async with self._operation():
            await self._ensure_loaded()
            skill = await self._register(request.skill, request.source_id)
            await self._emit_registered(skill)
            return skill

    async def generate_skill(self, request: GenerateSkillRequest) -> Skill:
        """Generate, govern and register an agent Skill; it is never approved implicitly.

        With ``parent_skill_id``, the generator also receives the ``REJECTED``
        parent and its recorded rejections, and the result joins the parent's
        lineage with the next revision number and a new Skill ID.

        Raises:
            SkillCreationDisabledError: If agent Skills are disabled.
            SkillLifecycleError: If the parent is not ``REJECTED``.
            SkillGenerationError: If the generator returns no valid Skill.
        """
        async with self._operation():
            self._require_agent_creation()
            await self._ensure_loaded()
            generator, parent = request.generator, None
            if request.parent_skill_id is not None:
                parent = await self._registry.get(SkillRef(skill_id=request.parent_skill_id))
                if parent.lifecycle.state is not SkillLifecycleState.REJECTED:
                    raise SkillLifecycleError("only a REJECTED Skill can be revised")
            feedback = await self._rejections(parent) if parent is not None else ()
            candidate = await generator.generate(
                SkillGenerationRequest(input=request.input, parent=parent, feedback=feedback)
            )
            if not isinstance(candidate, Skill):
                raise SkillGenerationError(f"{type(generator).__name__} did not return a Skill")
            try:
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
            skill = await self._register(candidate, request.source_id)
            await self._emit_registered(skill)
            await self._explain(
                "generate_skill",
                decision_type=DecisionType.CUSTOM,
                evidence_type=EvidenceType.MODEL_OUTPUT,
                summary=(
                    f"{generator.name} generated Skill "
                    f"{skill.metadata.name} {skill.metadata.version}"
                ),
                skill=skill,
                parent_skill_id=request.parent_skill_id or "",
                feedback_count=len(feedback),
            )
            return skill

    async def approve_skill(self, request: ApproveSkillRequest) -> Skill:
        """Record a human approval and activate a ``PENDING_APPROVAL`` Skill.

        The approval event is bound to the Skill ID, revision and content
        digest. It is submitted to feedback-manager, the active revision is
        persisted, and only then is the event resolved; if resolving fails,
        the Skill returns to ``PENDING_APPROVAL``.

        Raises:
            SkillLifecycleError: If the Skill is not pending.
            SkillApprovalError: If feedback or persistence fails, or another
                manager decided the Skill first.
            SkillRollbackError: If a failed approval could not be undone.
        """
        return await self._decide(request, approve=True)

    async def reject_skill(self, request: RejectSkillRequest) -> Skill:
        """Record a human rejection and retain the ``REJECTED`` revision for audit.

        The ``feedback`` text is later passed to a `SkillGenerator` through
        `generate_skill` with ``parent_skill_id``.

        Raises:
            SkillLifecycleError: If the Skill is not pending.
            SkillRejectionError: If feedback or persistence fails, or another
                manager decided the Skill first.
            SkillRollbackError: If a failed rejection could not be undone.
        """
        return await self._decide(request, approve=False)

    async def list_skills(self, request: SkillQuery) -> tuple[Skill, ...]:
        """Return registered revisions matching the lifecycle state and origin filters.

        ``SkillQuery()`` lists every revision; filter by
        ``SkillLifecycleState.PENDING_APPROVAL`` for the review queue.
        """
        async with self._operation():
            await self._ensure_loaded()
            return await self._registry.all(request)

    async def remove_skill(self, request: RemoveSkillRequest) -> None:
        """Delete a non-rejected revision from the catalog and its source.

        Raises:
            SkillNotFoundError: If the Skill does not exist.
            SkillLifecycleError: If the Skill is ``REJECTED``; rejections are kept for audit.
            SkillConflictError: If another manager changed the Skill meanwhile.
            SkillRollbackError: If a failed removal could not be undone.
        """
        async with self._operation():
            await self._ensure_loaded()
            async with self._mutation_lock:
                skill = await run_to_completion(self._remove(SkillRef(skill_id=request.skill_id)))
            await self._emit(
                "skill.removed", skill_id=skill.skill_id, skill_name=skill.metadata.name
            )

    async def build_bundle(self, request: BuildBundleRequest) -> SkillBundle:
        """Resolve dependencies and MCP capabilities into a `SkillBundle`.

        Raises:
            SkillBundleError: If a root is not ``ACTIVE``, roots repeat, or two
                Skills define the same prompt key differently.
            SkillDependencyError: If a dependency cannot be resolved.
            CapabilityResolutionError: If a required capability is unavailable.
        """
        async with self._operation():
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
            await self._emit(
                "skill.bundle.built",
                root_count=len(roots),
                skill_count=len(bundle.skills),
                capability_count=len(bundle.capabilities),
            )
            await self._explain(
                "build_bundle",
                decision_type=DecisionType.CUSTOM,
                evidence_type=EvidenceType.RULE,
                summary=f"resolved {len(resolved)} Skills from {len(roots)} roots",
                dependency_order=list(bundle.dependency_order),
                capabilities=sorted(capabilities),
            )
            return bundle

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
        async with self._operation():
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

    async def schedule_refresh(self, request: ScheduleRefreshRequest) -> AsyncScheduler:
        """Start a refresh-engine `AsyncScheduler` that calls `refresh` every ``interval`` seconds.

        Each scheduled refresh sends a ``SCHEDULED`` `RefreshRequest` with the
        request's ``mode`` and ``metadata``. The manager owns the scheduler and
        stops it in `aclose`.

        Raises:
            SkillGovernanceError: If a scheduler is already running.
            SkillManagerClosedError: If the manager is closing.
        """
        async with self._operation(), self._scheduler_lock:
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
                scheduled_refresh,
                request.interval,
                events=request.events,
                run_immediately=request.run_immediately,
            )
            await scheduler.start()
            self._scheduler = scheduler
            return scheduler

    async def aclose(self) -> None:
        """Stop new work, wait for running operations, and release owned resources.

        The owned scheduler is stopped, then the feedback manager, discovery
        provider and registry the manager created are closed; injected
        collaborators stay open for their owner. Every resource is closed even
        when another fails. Calling it again does nothing.

        Raises:
            ExceptionGroup: Of every failure while closing.
        """
        async with self._close_lock:
            if self._closed:
                return
            self._closing = True
            failures: list[Exception] = []
            async with self._scheduler_lock:
                if self._scheduler is not None:
                    try:
                        await self._scheduler.stop()
                    except Exception as error:
                        failures.append(error)
                    self._scheduler = None
            await self._idle.wait()
            for resource in self._owned:
                try:
                    await resource.aclose()
                except Exception as error:
                    failures.append(error)
            self._closed = True
        if failures:
            raise ExceptionGroup("SkillManager could not release every resource", failures)

    @asynccontextmanager
    async def _operation(self) -> AsyncGenerator[None]:
        if self._closing:
            raise SkillManagerClosedError("the SkillManager is closed")
        self._active += 1
        self._idle.clear()
        try:
            yield
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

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

    async def _register(self, skill: Skill, source_id: str | None) -> Skill:
        skill = await self._validate(skill)
        async with self._mutation_lock:
            skill = await self._govern(skill, strict=True)
            source = self._target_source(skill.skill_id, source_id)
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
            result = Skill.model_validate(result.model_dump())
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
            return skill
        approved = governance.approval_event_id is not None and await self._approval_is_recorded(
            skill
        )
        if governance.approval_event_id is not None and not approved:
            if strict:
                raise SkillGovernanceError("the approval event does not cover this Skill revision")
            skill = skill.replace(governance=governance.replace(approval_event_id=None))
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
        """Return whether a resolved human approval covers exactly this revision and content."""
        try:
            event = await self._feedback.get(
                FeedbackIdRequest(feedback_id=UUID(skill.governance.approval_event_id))
            )
        except FeedbackManagerError as error:
            raise SkillGovernanceError("approval evidence could not be verified") from error
        return event is not None and _covers(event, skill, approve=True)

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

    async def _write(self, skill: Skill, source: SkillSource | None) -> None:
        previous = await self._find(skill.skill_id)
        await self._registry.check_put(skill)
        if source is None:
            await self._registry.put(skill)
        else:
            await source.save(skill)
            try:
                await self._registry.put(skill)
            except Exception as error:
                restore = previous if self._owner.get(skill.skill_id) == source.source_id else None
                await _undo(error, _restore_document(source, skill.skill_id, restore))
                raise
            self._owner[skill.skill_id] = source.source_id
        self._mark_index_dirty()

    async def _transition(self, previous: Skill, current: Skill) -> None:
        """Compare-and-swap the lifecycle in the registry, then persist it to the source."""
        await self._registry.replace_lifecycle(
            LifecycleTransition(previous=previous, current=current)
        )
        self._mark_index_dirty()
        source = self._source_by_id.get(self._owner.get(current.skill_id, ""))
        if source is None:
            return
        try:
            await source.save(current)
        except Exception as error:
            await _undo(
                error,
                self._registry.replace_lifecycle(
                    LifecycleTransition(previous=current, current=previous)
                ),
            )
            raise

    async def _remove(self, ref: SkillRef) -> Skill:
        skill = await self._registry.get(ref)
        if skill.lifecycle.state is SkillLifecycleState.REJECTED:
            raise SkillLifecycleError("rejected revisions are retained for auditability")
        await self._registry.remove(skill)
        self._mark_index_dirty()
        source = self._source_by_id.get(self._owner.get(skill.skill_id, ""))
        if source is not None:
            try:
                await source.delete(ref)
            except Exception as error:
                await _undo(error, self._registry.put(skill))
                raise
        self._owner.pop(skill.skill_id, None)
        return skill

    async def _decide(
        self, request: ApproveSkillRequest | RejectSkillRequest, *, approve: bool
    ) -> Skill:
        async with self._operation():
            await self._ensure_loaded()
            async with self._mutation_lock:
                updated, event_id = await run_to_completion(
                    self._decide_locked(request, approve=approve)
                )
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
            await self._explain(
                f"{'approve' if approve else 'reject'}_skill",
                decision_type=DecisionType.APPROVAL if approve else DecisionType.REJECTION,
                evidence_type=EvidenceType.POLICY,
                summary=f"human reviewer {decision} Skill {updated.metadata.name}",
                skill=updated,
                feedback_id=event_id,
                reviewer=request.reviewer or "",
            )
            return updated

    async def _decide_locked(
        self, request: ApproveSkillRequest | RejectSkillRequest, *, approve: bool
    ) -> tuple[Skill, str]:
        failure = SkillApprovalError if approve else SkillRejectionError
        decision = "approved" if approve else "rejected"
        reason = request.reason if isinstance(request, ApproveSkillRequest) else request.feedback
        skill = await self._registry.get(SkillRef(skill_id=request.skill_id))
        if skill.lifecycle.state is not _PENDING:
            raise SkillLifecycleError(f"only a PENDING_APPROVAL Skill can be {decision}")
        if approve and skill.provenance.origin is SkillOrigin.AGENT:
            self._require_agent_creation()
        try:
            event = await self._feedback.submit(
                SubmitFeedbackRequest(
                    source=FeedbackSource.HUMAN,
                    category=FeedbackCategory.APPROVAL if approve else FeedbackCategory.REJECTION,
                    target=FeedbackTarget(type=_SKILL_TARGET, id=skill.skill_id),
                    payload={
                        "decision": decision,
                        "feedback": reason,
                        "reviewer": request.reviewer,
                    },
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
            if not _covers(event, skill, approve=approve, statuses=_UNREVIEWED):
                raise failure(
                    f"the idempotency key of this {decision} belongs to another feedback event"
                )
            handle = FeedbackIdRequest(feedback_id=event.feedback_id)
            await self._feedback.acknowledge(handle)
            await self._feedback.mark_handled(handle)
        except FeedbackManagerError as error:
            raise failure(f"{decision} feedback failed for Skill {skill.skill_id!r}") from error
        event_id = str(event.feedback_id)
        updated = skill.replace(
            lifecycle=SkillLifecycle(
                state=SkillLifecycleState.ACTIVE if approve else SkillLifecycleState.REJECTED,
                reason=reason,
            ),
            governance=SkillGovernance(
                approval_event_id=event_id if approve else None,
                rejection_event_id=None if approve else event_id,
                reviewer=request.reviewer,
                reason=reason,
            ),
        )
        try:
            await self._transition(skill, updated)
        except Exception as error:
            await _undo(
                error,
                self._feedback.reject(
                    CloseFeedbackRequest(
                        feedback_id=event.feedback_id, reason="the lifecycle change was not applied"
                    )
                ),
            )
            if isinstance(error, SkillRollbackError):
                raise
            raise failure(f"Skill {skill.skill_id!r} could not be {decision}") from error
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
        except FeedbackManagerError as error:
            await _undo(error, self._transition(updated, skill))
            raise failure(
                f"{decision} feedback for Skill {skill.skill_id!r} was not closed"
            ) from error
        return updated, event_id

    async def _rejections(self, parent: Skill) -> tuple[SkillFeedback, ...]:
        limit = self._config.feedback_context_limit
        if limit == 0:
            return ()
        events: Sequence[FeedbackEvent] = await self._feedback.query(
            FeedbackQuery(
                category=FeedbackCategory.REJECTION,
                target_type=_SKILL_TARGET,
                target_id=parent.skill_id,
                status=FeedbackStatus.REJECTED,
                newest_first=True,
                limit=limit,
            )
        )
        return tuple(
            SkillFeedback(
                feedback_id=str(event.feedback_id),
                payload=event.payload,
                metadata=event.metadata,
                created_at=event.created_at,
            )
            for event in events
        )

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
        snapshots = await asyncio.gather(*(_snapshot(source) for source in self._sources))
        failed: set[str] = set()
        for source, snapshot in zip(self._sources, snapshots, strict=True):
            if isinstance(snapshot, Exception):
                # One broken source must not hide the Skills of healthy sources.
                self._source_errors[source.source_id] = _describe(snapshot)
                logger.warning("skill_source_load_failed", extra={"source_id": source.source_id})
                failed.add(source.source_id)
            else:
                failed |= await run_to_completion(self._sync_source(source, snapshot))
        return failed

    async def _sync_source(self, source: SkillSource, snapshot: SkillSourceSnapshot) -> set[str]:
        source_id = source.source_id
        prefix = source_id + ":"
        for key in [
            key for key in self._source_errors if key == source_id or key.startswith(prefix)
        ]:
            del self._source_errors[key]
        previous = self._documents.get(source_id, {})
        current: dict[str, str] = {}
        failures = dict(snapshot.errors)
        for locator, content in sorted(snapshot.documents.items()):
            try:
                skill = await self._ingest(source_id, content, claimed=set(current.values()))
            except Exception as error:
                failures[locator] = _describe(error)
                continue
            self._owner[skill.skill_id] = source_id
            current[locator] = skill.skill_id
        for locator, reason in failures.items():
            self._source_errors[prefix + locator] = reason
            logger.warning("invalid_skill_ignored", extra={"source_id": source_id})
            # Keep the last good revision of a document that is temporarily unreadable.
            if locator in previous and previous[locator] not in current.values():
                current[locator] = previous[locator]
        for skill_id in set(previous.values()) - set(current.values()):
            await self._drop(skill_id, source_id)
        self._documents[source_id] = current
        self._mark_index_dirty()
        return {prefix + locator for locator in failures}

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

    async def _explain(
        self,
        action: str,
        *,
        decision_type: DecisionType,
        evidence_type: EvidenceType,
        summary: str,
        skill: Skill | None = None,
        **metadata: Any,
    ) -> None:
        runtime = self._setup.xai_runtime
        if runtime is None:
            return
        if skill is not None:
            metadata |= {
                "skill_id": skill.skill_id,
                "skill_name": skill.metadata.name,
                "skill_version": skill.metadata.version,
                "skill_revision": skill.revision,
                "content_digest": skill.content_digest,
                "lifecycle_state": skill.lifecycle.state.value,
            }
        try:
            await record_decision(
                runtime,
                EvidenceInput(evidence_type=evidence_type, summary=summary, metadata=metadata),
                DecisionInput(
                    selected_action=action, decision_type=decision_type, metadata=metadata
                ),
            )
        except Exception as error:
            # Explanations must never break a Skill operation.
            self._observability_errors.append(f"xai.{action}: {type(error).__name__}")
            logger.warning(
                "skill_xai_failed", extra={"action": action, "error_type": type(error).__name__}
            )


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
    statuses: frozenset[FeedbackStatus] = _RESOLVED,
) -> bool:
    """Return whether a feedback event records a human decision on exactly this revision."""
    category = FeedbackCategory.APPROVAL if approve else FeedbackCategory.REJECTION
    return (
        event.target.type == _SKILL_TARGET
        and event.target.id == skill.skill_id
        and event.category == category
        and event.source == FeedbackSource.HUMAN
        and event.status in statuses
        and event.payload.get("decision") == ("approved" if approve else "rejected")
        and event.metadata.get("skill_revision") == skill.revision
        and event.metadata.get("content_digest") == skill.content_digest
    )


async def _snapshot(source: SkillSource) -> SkillSourceSnapshot | Exception:
    try:
        return await source.load()
    except Exception as error:
        return error


async def _restore_document(source: SkillSource, skill_id: str, previous: Skill | None) -> None:
    if previous is None:
        await source.delete(SkillRef(skill_id=skill_id))
    else:
        await source.save(previous)


async def _undo(error: Exception, compensation: Any) -> None:
    """Await ``compensation`` after ``error``; raise both when the compensation fails too."""
    try:
        await compensation
    except Exception as failure:
        raise SkillRollbackError(
            "an operation failed and could not be rolled back", [error, failure]
        ) from None


__all__ = ["SkillManager"]
