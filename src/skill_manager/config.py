"""Immutable Skill Manager policy and setup."""

from __future__ import annotations

from collections.abc import Callable
from typing import Self

from agxai import XAIRuntime
from feedback_manager import FeedbackManager
from mcp_capability_router import Capability, CapabilityType, MCPRuntime
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator
from refresh_engine import RefreshEngine

from skill_manager._types import Key, SourceId
from skill_manager._xai import check_runtime
from skill_manager.discovery import DiscoveryProvider
from skill_manager.observability import SkillObservabilitySink
from skill_manager.registry import SkillRegistry
from skill_manager.requests import DEFAULT_MAX_STEPS
from skill_manager.sources import SkillSource
from skill_manager.validation import SkillValidator


class SkillManagerConfig(BaseModel):
    """Policy switches and resource limits for one `SkillManager`.

    Attributes:
        allow_agent_skill_creation: Accept agent-generated Skills at all.
        require_human_approval: Hold agent-generated Skills in
            ``PENDING_APPROVAL`` until a reviewer approves them.
        retain_unverified_rejections: Trust policy for loaded ``REJECTED``
            documents whose rejection event is not in the feedback store, or
            cannot be read from it. False (the default) excludes them and
            reports them in `SkillManager.source_errors`; True keeps them
            for audit and logs and emits ``skill.rejection.unverified``.
            Evidence that exists but does not match the revision is always
            refused.
        max_document_bytes: Largest Skill YAML document a source may supply
            or the manager may write.
        capability_candidate_limit: Candidates requested from
            `MCPRuntime.retrieve` per required capability name.
        capability_concurrency: Capability names resolved at the same time
            while building one bundle.
        capability_type: Only resolve MCP capabilities of this type.
        capability_server_id: Only resolve MCP capabilities from this server.
        capability_filter: Extra predicate every resolved MCP capability must pass.
        include_unhealthy_capabilities: Also resolve capabilities of unhealthy servers.
        capability_cache_size: Resolved capabilities kept between bundle builds.
        feedback_context_limit: Rejection events passed to a `SkillGenerator`
            when it revises a parent Skill.
        dependency_max_steps: Candidate selections one dependency resolution
            may try before giving up, bounding worst-case backtracking.
        error_history_size: Observability sink failures retained on
            `SkillManager.observability_errors`. XAI evidence failures are handled
            separately through `SkillEvidenceError`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    allow_agent_skill_creation: bool = True
    require_human_approval: bool = False
    retain_unverified_rejections: bool = False
    max_document_bytes: int = Field(default=1_000_000, ge=1)
    capability_candidate_limit: int = Field(default=50, ge=1, le=1000)
    capability_concurrency: int = Field(default=8, ge=1, le=256)
    capability_type: CapabilityType | None = None
    capability_server_id: Key | None = None
    capability_filter: Callable[[Capability], bool] | None = None
    include_unhealthy_capabilities: bool = False
    capability_cache_size: int = Field(default=1024, ge=0)
    feedback_context_limit: int = Field(default=20, ge=0, le=1000)
    dependency_max_steps: int = Field(default=DEFAULT_MAX_STEPS, ge=1)
    error_history_size: int = Field(default=100, ge=1)


class SkillManagerSetup(BaseModel):
    """The single input of `SkillManager`: its policy and every collaborator.

    Every collaborator is injected fully built, so each downstream package
    keeps all of its own options. Omitted collaborators get defaults; the
    manager owns and closes only the defaults it creates.

    Attributes:
        config: Policy switches and limits.
        sources: Skill sources; the first is the default write target.
        registry: Catalog; defaults to `InMemorySkillRegistry`.
        discovery: Discovery provider; defaults to an in-memory
            `RetrievalLoomDiscoveryProvider`.
        validator: Application policy run on every registered, generated and
            loaded Skill; none by default, since the Skill model already
            enforces schema, lifecycle and governance rules.
        feedback_manager: Records approvals and rejections; defaults to an
            in-memory `FeedbackManager`.
        mcp_runtime: Resolves required MCP capabilities in `build_bundle`.
        refresh_engine: Refreshed before sources are reloaded in `refresh`.
        xai_runtime: The AGXAI runtime that receives the mandatory evidence
            and decision of every governed operation. It must use
            ``FailureMode.FAIL_CLOSED`` or ``FailureMode.STRICT`` and have at
            least one `XAIPlugin`, so evidence is never silently lost. When
            omitted, the manager creates and closes a ``STRICT`` runtime whose
            `InMemorySkillEvidence` plugin keeps evidence in memory only.
        observability_sink: Receives sanitized lifecycle events.

    Raises:
        pydantic.ValidationError: If a ``source_id`` is invalid or repeated,
            or ``xai_runtime`` could lose evidence.
    """

    model_config = ConfigDict(
        frozen=True, extra="forbid", arbitrary_types_allowed=True, hide_input_in_errors=True
    )

    config: SkillManagerConfig = Field(default_factory=SkillManagerConfig)
    sources: tuple[SkillSource, ...] = ()
    registry: SkillRegistry | None = None
    discovery: DiscoveryProvider | None = None
    validator: SkillValidator | None = None
    feedback_manager: FeedbackManager | None = None
    mcp_runtime: MCPRuntime | None = None
    refresh_engine: RefreshEngine | None = None
    xai_runtime: XAIRuntime | None = None
    observability_sink: SkillObservabilitySink | None = None

    @model_validator(mode="after")
    def _check_collaborators(self) -> Self:
        ids = [source.source_id for source in self.sources]
        try:
            _SOURCE_IDS.validate_python(ids)
        except ValidationError:
            raise ValueError("every Skill source must have a valid source_id") from None
        if len(set(ids)) != len(ids):
            raise ValueError("Skill source IDs must be unique")
        if self.xai_runtime is not None:
            check_runtime(self.xai_runtime)
        return self


_SOURCE_IDS = TypeAdapter(list[SourceId])


__all__ = ["SkillManagerConfig", "SkillManagerSetup"]
