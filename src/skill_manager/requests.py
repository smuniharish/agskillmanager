"""Single-object inputs for every public Skill Manager operation.

Each operation takes one frozen, validated request model, mirroring the
request objects of the downstream packages (RetrievalLoom, feedback-manager,
mcp-capability-router, refresh-engine and agxai). Invalid input fails when the
request is built, with `pydantic.ValidationError`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated, Any

from feedback_manager import ExecutionContext
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from refresh_engine import EventPublisher, RefreshMode

from skill_manager.generation import SkillGenerator
from skill_manager.models import Skill, SkillLifecycleState, SkillOrigin

_SECRET_KEY = re.compile(r"(?:secret|password|token|credential|api[_-]?key|authorization)", re.I)
_Text = Annotated[str, StringConstraints(min_length=1)]


class RequestModel(BaseModel):
    """Base for frozen, extra-forbid request models that may hold arbitrary objects."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)


def _reject_secret_keys(metadata: Mapping[str, Any]) -> None:
    for key, value in metadata.items():
        if _SECRET_KEY.search(key):
            raise ValueError("feedback metadata may not contain credential-like keys")
        if isinstance(value, Mapping):
            _reject_secret_keys(value)
        elif isinstance(value, (tuple, list)):
            for item in value:
                if isinstance(item, Mapping):
                    _reject_secret_keys(item)


class LoadSkillRequest(RequestModel):
    """Input of `SkillManager.load`.

    Attributes:
        name_or_skill_id: An immutable Skill ID (``sk_...``) or a Skill name.
        version: Exact version to load by name; the highest active version otherwise.
    """

    name_or_skill_id: _Text
    version: _Text | None = None


class SkillLookup(RequestModel):
    """Input of `SkillRegistry.by_name`.

    Attributes:
        name: Skill name.
        version: Exact version; the highest active PEP 440 version otherwise.
    """

    name: _Text
    version: _Text | None = None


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
        version: Skill version.
        tag: A tag the Skill carries.
        capability: A capability name the Skill requires.
    """

    name: _Text | None = None
    version: _Text | None = None
    tag: _Text | None = None
    capability: _Text | None = None

    def matches(self, skill: Skill) -> bool:
        """Return whether ``skill`` satisfies every set filter."""
        return (
            (self.name is None or skill.metadata.name == self.name)
            and (self.version is None or skill.metadata.version == self.version)
            and (self.tag is None or self.tag in skill.metadata.tags)
            and (
                self.capability is None
                or any(item.name == self.capability for item in skill.capabilities)
            )
        )


class DiscoverSkillsRequest(RequestModel):
    """Input of `SkillManager.discover` and `DiscoveryProvider.discover`.

    Attributes:
        query: Natural-language task description; blank lists active Skills by ID.
        top_k: Maximum number of Skills.
        filters: Exact-match filters.
    """

    query: str
    top_k: int = Field(default=5, ge=1)
    filters: SkillDiscoveryFilters = Field(default_factory=SkillDiscoveryFilters)

    def matches(self, skill: Skill) -> bool:
        """Return whether ``skill`` is ``ACTIVE`` and satisfies every filter."""
        return skill.lifecycle.state is SkillLifecycleState.ACTIVE and self.filters.matches(skill)


class RegisterSkillRequest(RequestModel):
    """Input of `SkillManager.register_skill`.

    Attributes:
        skill: The revision to register.
        source_id: Source to persist to; defaults to the first source.
    """

    skill: Skill
    source_id: _Text | None = None


class GenerateSkillRequest(RequestModel):
    """Input of `SkillManager.generate_skill`.

    Attributes:
        generator: Produces the candidate Skill.
        input: Task description, prompt or structured input for the generator.
        parent_skill_id: Rejected revision to improve; its rejections are
            passed to the generator and the result joins its lineage.
        source_id: Source to persist to; defaults to the first source.
    """

    generator: SkillGenerator
    input: Any
    parent_skill_id: _Text | None = None
    source_id: _Text | None = None


class _ReviewRequest(RequestModel):
    skill_id: _Text
    reviewer: _Text | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    execution_context: ExecutionContext | None = None
    idempotency_key: _Text | None = None

    @field_validator("metadata")
    @classmethod
    def _no_secret_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        _reject_secret_keys(value)
        return value


class ApproveSkillRequest(_ReviewRequest):
    """Input of `SkillManager.approve_skill`.

    Attributes:
        skill_id: The ``PENDING_APPROVAL`` revision to activate.
        reviewer: Who approved it.
        reason: Why it was approved.
        metadata: Non-secret feedback metadata; credential-like keys are rejected.
        execution_context: Agent run context forwarded to feedback-manager.
        idempotency_key: Deduplicates the submitted feedback event.
    """

    reason: _Text | None = None


class RejectSkillRequest(_ReviewRequest):
    """Input of `SkillManager.reject_skill`.

    Attributes:
        skill_id: The ``PENDING_APPROVAL`` revision to reject.
        feedback: Non-blank reviewer feedback, later passed to a `SkillGenerator`.
        reviewer: Who rejected it.
        metadata: Non-secret feedback metadata; credential-like keys are rejected.
        execution_context: Agent run context forwarded to feedback-manager.
        idempotency_key: Deduplicates the submitted feedback event.
    """

    feedback: str

    @field_validator("feedback")
    @classmethod
    def _feedback_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("rejection feedback must not be empty")
        return value


class BuildBundleRequest(RequestModel):
    """Input of `SkillManager.build_bundle`.

    Attributes:
        skills: Root Skills, or their IDs or names.
        metadata: Extra bundle metadata; ``root_skill_ids`` is always set by the manager.
    """

    skills: tuple[Skill | str, ...] = Field(min_length=1)
    metadata: dict[str, str] = Field(default_factory=dict)


class ScheduleRefreshRequest(RequestModel):
    """Input of `SkillManager.schedule_refresh`.

    Attributes:
        interval: Seconds between refreshes.
        run_immediately: Refresh once as soon as the scheduler starts.
        events: refresh-engine publisher for scheduler lifecycle events.
        mode: refresh-engine mode of every scheduled refresh.
        metadata: Metadata attached to every scheduled `RefreshRequest`.
    """

    interval: float = Field(gt=0)
    run_immediately: bool = False
    events: EventPublisher | None = None
    mode: RefreshMode = RefreshMode.INCREMENTAL
    metadata: dict[str, Any] = Field(default_factory=dict)


class ResolveDependenciesRequest(RequestModel):
    """Input of `resolve_dependencies`.

    Attributes:
        roots: Skills whose dependencies are resolved.
        catalog: Candidate revisions; only ``ACTIVE`` ones are used.
    """

    roots: tuple[Skill, ...]
    catalog: tuple[Skill, ...]


class SkillYamlDocument(RequestModel):
    """Input of `parse_skill_yaml`.

    Attributes:
        content: The YAML text.
        max_bytes: Largest accepted UTF-8 size.
    """

    content: str
    max_bytes: int = Field(default=1_000_000, ge=1)


__all__ = [
    "ApproveSkillRequest",
    "BuildBundleRequest",
    "DiscoverSkillsRequest",
    "GenerateSkillRequest",
    "LoadSkillRequest",
    "RegisterSkillRequest",
    "RejectSkillRequest",
    "RequestModel",
    "ResolveDependenciesRequest",
    "ScheduleRefreshRequest",
    "SkillDiscoveryFilters",
    "SkillLookup",
    "SkillQuery",
    "SkillYamlDocument",
]
