"""Single-object inputs for every public Skill Manager operation.

Each operation takes one frozen, validated request model, mirroring the
request objects of the downstream packages (RetrievalLoom, feedback-manager,
mcp-capability-router, refresh-engine and agxai). Invalid input fails when the
request is built, with `pydantic.ValidationError`; input values are never
echoed in the error. Domain models such as `Skill` are validated again when a
request receives them, including every nested model, so instances built with
``model_construct`` cannot bypass validation.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Annotated, Any, Self

from feedback_manager import ExecutionContext
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from refresh_engine import EventPublisher, RefreshMode

from skill_manager._frozen import FREEZE, NO_SECRET_KEYS, FrozenDict, SafeJson
from skill_manager._types import (
    Key,
    Label,
    Paragraph,
    Query,
    SkillId,
    SkillName,
    SkillVersion,
    SourceId,
    version_key,
)
from skill_manager.generation import SkillGenerator
from skill_manager.models import Skill, SkillLifecycleState, SkillOrigin

RESERVED_FEEDBACK_KEYS = frozenset({"skill_id", "skill_revision", "content_digest"})
"""Feedback metadata keys the manager sets itself to bind a decision to one revision."""


class RequestModel(BaseModel):
    """Base for frozen, extra-forbid request models that may hold arbitrary objects."""

    model_config = ConfigDict(
        frozen=True, extra="forbid", arbitrary_types_allowed=True, hide_input_in_errors=True
    )


class SkillRef(RequestModel):
    """Input of `SkillRegistry.get` and `SkillSource.delete`.

    Attributes:
        skill_id: The immutable Skill ID.
    """

    skill_id: SkillId


class LoadSkillRequest(RequestModel):
    """Input of `SkillManager.load`.

    Attributes:
        name_or_skill_id: An immutable Skill ID (``sk_...``) or a Skill name.
        version: Exact version to load by name; the highest active version otherwise.
    """

    name_or_skill_id: Label
    version: SkillVersion | None = None

    @model_validator(mode="after")
    def _valid_reference(self) -> Self:
        if self.name_or_skill_id.startswith("sk_"):
            SkillRef(skill_id=self.name_or_skill_id)
            if self.version is not None:
                raise ValueError("version applies only to a lookup by name")
        else:
            SkillLookup(name=self.name_or_skill_id)
        return self


class SkillLookup(RequestModel):
    """Input of `SkillRegistry.by_name`.

    Attributes:
        name: Skill name.
        version: Exact version, compared by PEP 440 equality; the highest
            active version otherwise.
    """

    name: SkillName
    version: SkillVersion | None = None


class SkillQuery(RequestModel):
    """Input of `SkillManager.list_skills` and `SkillRegistry.all`.

    Attributes:
        states: Lifecycle states to keep; every state when None.
        origins: Origins to keep; every origin when None.
    """

    states: frozenset[SkillLifecycleState] | None = None
    origins: frozenset[SkillOrigin] | None = None

    def matches(self, skill: Skill) -> bool:
        """Return whether ``skill`` passes the state and origin filters."""
        return (self.states is None or skill.lifecycle.state in self.states) and (
            self.origins is None or skill.provenance.origin in self.origins
        )


class SkillDiscoveryFilters(RequestModel):
    """Exact-match discovery filters; unset fields do not filter.

    Attributes:
        name: Skill name.
        version: Skill version, compared by PEP 440 equality.
        tag: A tag the Skill carries.
        capability: A capability name the Skill requires.
    """

    name: SkillName | None = None
    version: SkillVersion | None = None
    tag: Label | None = None
    capability: Label | None = None

    def matches(self, skill: Skill) -> bool:
        """Return whether ``skill`` satisfies every set filter."""
        return (
            (self.name is None or skill.metadata.name == self.name)
            and (
                self.version is None
                or version_key(skill.metadata.version) == version_key(self.version)
            )
            and (self.tag is None or self.tag in skill.metadata.tags)
            and (
                self.capability is None
                or any(item.name == self.capability for item in skill.capabilities)
            )
        )


MAX_TOP_K = 1000
"""Most Skills one discovery returns; larger result sets should be paged by the caller."""


class DiscoverSkillsRequest(RequestModel):
    """Input of `SkillManager.discover` and `DiscoveryProvider.discover`.

    Attributes:
        query: Natural-language task description of at most 8000 characters;
            blank lists active Skills by ID.
        top_k: 1 to 1000 Skills.
        filters: Exact-match filters.
    """

    query: Query
    top_k: int = Field(default=5, ge=1, le=MAX_TOP_K)
    filters: SkillDiscoveryFilters = Field(default_factory=SkillDiscoveryFilters)

    def matches(self, skill: Skill) -> bool:
        """Return whether ``skill`` is ``ACTIVE`` and satisfies every filter."""
        return skill.lifecycle.state is SkillLifecycleState.ACTIVE and self.filters.matches(skill)


class IndexSkillsRequest(RequestModel):
    """Input of `DiscoveryProvider.index`.

    Attributes:
        skills: The complete set of discoverable Skills, replacing the previous index.
    """

    skills: tuple[Skill, ...]


class RegisterSkillRequest(RequestModel):
    """Input of `SkillManager.register_skill`.

    Attributes:
        skill: The revision to register; validated again at this boundary.
        source_id: Source to persist to; defaults to the owning source of an
            existing Skill, then the first source.
    """

    skill: Skill
    source_id: SourceId | None = None


class GenerateSkillRequest(RequestModel):
    """Input of `SkillManager.generate_skill`.

    Attributes:
        generator: Produces the candidate Skill.
        input: Task description, prompt or structured input for the generator.
        parent_skill_id: ``REJECTED`` revision to improve; its rejections are
            passed to the generator and the result joins its lineage.
        source_id: Source to persist to; defaults to the first source.
        execution_context: Agent run context. Its ``tenant_id`` scopes the
            parent's rejections: only that tenant's are passed to the
            generator, and without a tenant only unscoped ones are. It is
            forwarded to the generator and correlates the AGXAI run.
    """

    generator: SkillGenerator
    input: Any
    parent_skill_id: SkillId | None = None
    source_id: SourceId | None = None
    execution_context: ExecutionContext | None = None


def _no_reserved_keys(value: Mapping[str, Any]) -> Mapping[str, Any]:
    if RESERVED_FEEDBACK_KEYS.intersection(value):
        raise ValueError(
            "feedback metadata may not set " + ", ".join(sorted(RESERVED_FEEDBACK_KEYS))
        )
    return value


FeedbackMetadata = Annotated[SafeJson, AfterValidator(_no_reserved_keys)]
"""Non-secret, deeply immutable feedback metadata without reserved keys."""


class _ReviewRequest(RequestModel):
    skill_id: SkillId
    reviewer: Label | None = None
    metadata: FeedbackMetadata = Field(default_factory=FrozenDict)
    execution_context: ExecutionContext | None = None
    idempotency_key: Key | None = None


class ApproveSkillRequest(_ReviewRequest):
    """Input of `SkillManager.approve_skill`.

    Attributes:
        skill_id: The ``PENDING_APPROVAL`` revision to activate.
        reviewer: Who approved it.
        reason: Why it was approved.
        metadata: Non-secret feedback metadata; credential-like keys at any
            depth and the reserved keys ``skill_id``, ``skill_revision`` and
            ``content_digest`` are rejected.
        execution_context: Agent run context forwarded to feedback-manager.
        idempotency_key: Deduplicates the submitted feedback event.
    """

    reason: Paragraph | None = None


class RejectSkillRequest(_ReviewRequest):
    """Input of `SkillManager.reject_skill`.

    Attributes:
        skill_id: The ``PENDING_APPROVAL`` revision to reject.
        feedback: Non-blank reviewer feedback, later passed to a `SkillGenerator`.
        reviewer: Who rejected it.
        metadata: Non-secret feedback metadata; see `ApproveSkillRequest.metadata`.
        execution_context: Agent run context forwarded to feedback-manager.
        idempotency_key: Deduplicates the submitted feedback event.
    """

    feedback: Paragraph


class RemoveSkillRequest(RequestModel):
    """Input of `SkillManager.remove_skill`.

    Attributes:
        skill_id: The ``ACTIVE`` or ``PENDING_APPROVAL`` Skill to remove;
            ``REJECTED`` revisions are kept as audit history.
    """

    skill_id: SkillId


class LifecycleTransition(RequestModel):
    """Input of `SkillRegistry.replace_lifecycle`: a compare-and-swap of one revision.

    Attributes:
        previous: The stored revision the change was decided against.
        current: The same revision with the new lifecycle and governance.
    """

    previous: Skill
    current: Skill

    @model_validator(mode="after")
    def _same_revision(self) -> Self:
        if self.previous.content_digest != self.current.content_digest:
            raise ValueError("a lifecycle transition may change only lifecycle and governance")
        return self


def _bundle_metadata(value: Mapping[str, str]) -> Mapping[str, str]:
    if "root_skill_ids" in value:
        raise ValueError("root_skill_ids is set by the manager")
    return value


class BuildBundleRequest(RequestModel):
    """Input of `SkillManager.build_bundle`.

    Attributes:
        skills: 1 to 100 root Skills, or their IDs or names.
        metadata: Up to 64 extra non-secret entries; ``root_skill_ids`` is set
            by the manager.
    """

    skills: Annotated[tuple[Skill | Label, ...], Field(min_length=1, max_length=100)]
    metadata: Annotated[
        Mapping[Key, Paragraph],
        Field(max_length=64),
        NO_SECRET_KEYS,
        AfterValidator(_bundle_metadata),
        FREEZE,
    ] = Field(default_factory=FrozenDict)


def _finite(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError("value must be finite")
    return value


class ScheduleRefreshRequest(RequestModel):
    """Input of `SkillManager.schedule_refresh`.

    Attributes:
        interval: Finite seconds between refreshes.
        run_immediately: Refresh once as soon as the scheduler starts.
        events: refresh-engine publisher for scheduler lifecycle events.
        mode: refresh-engine mode of every scheduled refresh.
        metadata: Non-secret metadata attached to every scheduled `RefreshRequest`.
    """

    interval: Annotated[float, Field(gt=0), AfterValidator(_finite)]
    run_immediately: bool = False
    events: EventPublisher | None = None
    mode: RefreshMode = RefreshMode.INCREMENTAL
    metadata: SafeJson = Field(default_factory=FrozenDict)


DEFAULT_MAX_STEPS = 100_000
"""Default bound on candidate selections during one dependency resolution."""


class ResolveDependenciesRequest(RequestModel):
    """Input of `resolve_dependencies`.

    Attributes:
        roots: 1 to 100 distinct ``ACTIVE`` Skills whose dependencies are resolved.
        catalog: Candidate revisions; only ``ACTIVE`` ones are used.
        max_steps: Candidate selections allowed before resolution gives up,
            bounding worst-case backtracking.
    """

    roots: Annotated[tuple[Skill, ...], Field(min_length=1, max_length=100)]
    catalog: tuple[Skill, ...]
    max_steps: int = Field(default=DEFAULT_MAX_STEPS, ge=1)

    @model_validator(mode="after")
    def _active_distinct_roots(self) -> Self:
        ids = [root.skill_id for root in self.roots]
        if len(ids) != len(set(ids)):
            raise ValueError("root Skills must be distinct")
        if any(root.lifecycle.state is not SkillLifecycleState.ACTIVE for root in self.roots):
            raise ValueError("root Skills must be ACTIVE")
        return self


class SkillYamlDocument(RequestModel):
    """Input of `parse_skill_yaml`.

    Attributes:
        content: The YAML text.
        max_bytes: Largest accepted UTF-8 size.
    """

    content: str
    max_bytes: int = Field(default=1_000_000, ge=1)


__all__ = [
    "DEFAULT_MAX_STEPS",
    "MAX_TOP_K",
    "RESERVED_FEEDBACK_KEYS",
    "ApproveSkillRequest",
    "BuildBundleRequest",
    "DiscoverSkillsRequest",
    "FeedbackMetadata",
    "GenerateSkillRequest",
    "IndexSkillsRequest",
    "LifecycleTransition",
    "LoadSkillRequest",
    "RegisterSkillRequest",
    "RejectSkillRequest",
    "RemoveSkillRequest",
    "RequestModel",
    "ResolveDependenciesRequest",
    "ScheduleRefreshRequest",
    "SkillDiscoveryFilters",
    "SkillLookup",
    "SkillQuery",
    "SkillRef",
    "SkillYamlDocument",
]
