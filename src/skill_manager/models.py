"""Immutable, validated Skill domain models."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Self
from uuid import UUID

from mcp_capability_router import Capability
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from skill_manager._frozen import FREEZE, NO_SECRET_KEYS, FrozenDict
from skill_manager._types import (
    Instruction,
    Key,
    Label,
    Locator,
    Paragraph,
    SkillId,
    SkillName,
    SkillVersion,
    new_skill_id,
)

_CAPABILITY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")
MAX_REVISION = 2**31 - 1
"""Highest Skill revision; it fits a signed 32-bit database integer."""


class FrozenModel(BaseModel):
    """Base for frozen, extra-forbid domain models.

    Collections are tuples and mappings are `FrozenDict` values, so a validated
    model cannot change after construction. Instances are validated again
    whenever they are passed into another model, so an instance built with
    ``model_construct`` cannot smuggle invalid values past a trust boundary.
    Input values are never echoed in validation errors.
    """

    model_config = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True, revalidate_instances="always"
    )

    def replace(self, **changes: Any) -> Self:
        """Return a copy with ``changes`` applied and every validator run again.

        Unlike ``model_copy(update=...)``, the result, including every nested
        model, is always valid.

        Raises:
            pydantic.ValidationError: If the changed model is invalid.
        """
        return type(self).model_validate({**dict(self), **changes})


class SkillLifecycleState(StrEnum):
    """Supported Skill lifecycle states."""

    ACTIVE = "ACTIVE"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    REJECTED = "REJECTED"


class SkillOrigin(StrEnum):
    """Origin category for a Skill revision."""

    HUMAN = "human"
    AGENT = "agent"
    IMPORTED = "imported"
    SYSTEM = "system"


def _unique_tags(tags: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(tags))


class SkillMetadata(FrozenModel):
    """Human-readable identity and semantic version metadata.

    Attributes:
        name: Lowercase hyphenated name of at most 64 characters.
        version: PEP 440 version, stored normalized.
        description: What the Skill does, at most 4000 characters.
        tags: Up to 32 distinct single-line tags; duplicates are dropped.
    """

    name: SkillName
    version: SkillVersion
    description: Paragraph
    tags: Annotated[
        tuple[Annotated[str, Field(max_length=64)], ...],
        AfterValidator(_unique_tags),
        Field(max_length=32),
    ] = ()

    @model_validator(mode="after")
    def _single_line_tags(self) -> Self:
        if any(not tag.strip() or tag != tag.strip() or not tag.isprintable() for tag in self.tags):
            raise ValueError("tags must be non-blank, printable and without surrounding spaces")
        return self


class SkillDependency(FrozenModel):
    """A named Skill requirement with a PEP 440 version constraint.

    Attributes:
        name: Name of the required Skill.
        version: ``*`` for any version, or a non-empty PEP 440 specifier set.
    """

    name: SkillName
    version: str = "*"

    @model_validator(mode="after")
    def _valid_specifier(self) -> Self:
        if self.version != "*":
            try:
                SpecifierSet(self.version)
            except InvalidSpecifier as error:
                raise ValueError("version must be '*' or a PEP 440 specifier set") from error
            if not self.version.strip():
                raise ValueError("use '*' to accept any version")
        return self


class SkillCapability(FrozenModel):
    """A required MCP capability, by name or capability ID.

    Attributes:
        name: 1 to 200 letters, digits, ``.``, ``_``, ``:``, ``/`` or ``-``.
    """

    name: str

    @model_validator(mode="after")
    def _valid_name(self) -> Self:
        if not _CAPABILITY_NAME.fullmatch(self.name):
            raise ValueError("capability name must contain 1 to 200 safe characters")
        return self


class SkillReference(FrozenModel):
    """A safe, source-relative resource reference.

    Attributes:
        name: Resource name in Skill-name format.
        path: Relative POSIX path without traversal, drive or scheme.
    """

    name: SkillName
    path: Annotated[str, Field(min_length=1, max_length=1024)]

    @model_validator(mode="after")
    def _safe_path(self) -> Self:
        path = self.path
        if not path.isprintable() or "\\" in path or path.startswith(("/", "~")):
            raise ValueError("resource path must be a safe relative POSIX path")
        parts = path.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError("resource path may not contain empty, '.' or '..' segments")
        if ":" in parts[0]:
            raise ValueError("resource path may not include a drive or URI scheme")
        return self


class SkillProvenance(FrozenModel):
    """Origin and lineage facts for this Skill revision.

    Attributes:
        origin: Who authored the revision.
        created_at: Timezone-aware creation time.
        source: Where it came from, such as a generator name or URL without credentials.
        generation_context: Up to 64 non-secret context entries.
        parent_skill_ids: Up to 16 distinct revisions this one derives from.
    """

    origin: SkillOrigin = SkillOrigin.HUMAN
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    source: Locator | None = None
    generation_context: Annotated[
        Mapping[Key, Paragraph], Field(max_length=64), NO_SECRET_KEYS, FREEZE
    ] = Field(default_factory=FrozenDict)
    parent_skill_ids: Annotated[tuple[SkillId, ...], Field(max_length=16)] = ()


class SkillLifecycle(FrozenModel):
    """Current lifecycle state and transition timestamp."""

    state: SkillLifecycleState = SkillLifecycleState.ACTIVE
    changed_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    reason: Paragraph | None = None


def _event_id(value: str) -> str:
    try:
        return str(UUID(value))
    except ValueError as error:
        raise ValueError("event IDs must be UUIDs") from error


_EventId = Annotated[str, AfterValidator(_event_id)]


class SkillGovernance(FrozenModel):
    """Approval and rejection audit references owned by the Skill domain.

    Attributes:
        approval_event_id: feedback-manager approval event of an ``ACTIVE`` revision.
        rejection_event_id: feedback-manager rejection event of a ``REJECTED`` revision.
        reviewer: Who made the decision.
        reason: Why.
    """

    approval_event_id: _EventId | None = None
    rejection_event_id: _EventId | None = None
    reviewer: Label | None = None
    reason: Paragraph | None = None


_PROMPTS = Annotated[Mapping[Key, Instruction], Field(max_length=100), NO_SECRET_KEYS, FREEZE]


class Skill(FrozenModel):
    """Canonical, immutable Skill revision.

    ``skill_id`` names one Skill; its name and version never change. Its
    content may change only together with a higher ``revision``, and the
    content of a stored revision never changes. Lifecycle state and
    governance evidence must agree:

    - ``REJECTED`` requires a rejection event and no approval event.
    - ``ACTIVE`` forbids a rejection event.
    - ``PENDING_APPROVAL`` carries no events, reviewer or reason.
    - An approval event requires ``ACTIVE``.

    Attributes:
        skill_id: ``sk_`` plus a ULID; generated when omitted.
        revision: 1 to 2**31 - 1.
        instructions: 1 to 100 instructions, at most 100000 characters together.
        dependencies: Up to 100 distinct required Skill names.
        capabilities: Up to 100 distinct required MCP capabilities.
        resources: Up to 100 resource references.
        prompts: Up to 100 named prompt templates without credential-like keys.
    """

    api_version: str = "1.0"
    kind: str = "skill"
    skill_id: SkillId = Field(default_factory=new_skill_id)
    revision: Annotated[int, Field(ge=1, le=MAX_REVISION)] = 1
    metadata: SkillMetadata
    instructions: Annotated[tuple[Instruction, ...], Field(min_length=1, max_length=100)]
    dependencies: Annotated[tuple[SkillDependency, ...], Field(max_length=100)] = ()
    capabilities: Annotated[tuple[SkillCapability, ...], Field(max_length=100)] = ()
    resources: Annotated[tuple[SkillReference, ...], Field(max_length=100)] = ()
    prompts: _PROMPTS = Field(default_factory=FrozenDict)
    provenance: SkillProvenance = Field(default_factory=SkillProvenance)
    lifecycle: SkillLifecycle = Field(default_factory=SkillLifecycle)
    governance: SkillGovernance = Field(default_factory=SkillGovernance)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.api_version != "1.0":
            raise ValueError(f"unsupported Skill schema version: {self.api_version!r}")
        if self.kind != "skill":
            raise ValueError("kind must be 'skill'")
        if sum(len(item) for item in self.instructions) > 100_000:
            raise ValueError("instructions may contain at most 100000 characters together")
        for label, names in (
            ("dependency names", [item.name for item in self.dependencies]),
            ("required capabilities", [item.name for item in self.capabilities]),
            ("resource names", [item.name for item in self.resources]),
            ("parent Skill IDs", list(self.provenance.parent_skill_ids)),
        ):
            if len(names) != len(set(names)):
                raise ValueError(f"duplicate {label} are not allowed")
        if self.skill_id in self.provenance.parent_skill_ids:
            raise ValueError("a Skill cannot be its own parent")
        _check_governance(self.lifecycle.state, self.governance)
        return self

    @property
    def content_digest(self) -> str:
        """Return the SHA-256 of everything a reviewer approves.

        It covers the ID, revision, metadata, instructions, dependencies,
        capabilities, resources, prompts and provenance, but not the lifecycle
        or governance, so any content change yields a new digest.
        """
        content = self.model_dump(mode="json", exclude={"lifecycle", "governance"})
        encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode()).hexdigest()


def _check_governance(state: SkillLifecycleState, governance: SkillGovernance) -> None:
    approved, rejected = governance.approval_event_id, governance.rejection_event_id
    if approved and rejected:
        raise ValueError("a Skill cannot carry both approval and rejection evidence")
    if state is SkillLifecycleState.REJECTED and not rejected:
        raise ValueError("a REJECTED Skill requires a rejection event")
    if state is not SkillLifecycleState.REJECTED and rejected:
        raise ValueError("only a REJECTED Skill may carry a rejection event")
    if approved and state is not SkillLifecycleState.ACTIVE:
        raise ValueError("only an ACTIVE Skill may carry an approval event")
    if state is SkillLifecycleState.PENDING_APPROVAL and (governance.reviewer or governance.reason):
        raise ValueError("a PENDING_APPROVAL Skill carries no review decision")


class SkillBundle(FrozenModel):
    """Resolved Skill data for an application; this value is not a runtime.

    Attributes:
        skills: The resolved Skills in dependency-first order.
        instructions: Every instruction of ``skills``, in order.
        dependency_order: Skill IDs of ``skills``.
        dependencies: Every declared dependency of ``skills``.
        capabilities: Required capability name to the selected MCP capabilities.
        resources: Every resource reference of ``skills``.
        prompts: The merged prompt templates.
        provenance: Provenance of each of ``skills``.
        metadata: Caller metadata plus ``root_skill_ids``.
    """

    skills: tuple[Skill, ...]
    instructions: tuple[str, ...]
    dependency_order: tuple[str, ...]
    dependencies: tuple[SkillDependency, ...]
    capabilities: Annotated[Mapping[str, tuple[Capability, ...]], FREEZE] = Field(
        default_factory=FrozenDict
    )
    resources: tuple[SkillReference, ...] = ()
    prompts: Annotated[Mapping[str, str], FREEZE] = Field(default_factory=FrozenDict)
    provenance: tuple[SkillProvenance, ...]
    metadata: Annotated[Mapping[str, str], FREEZE] = Field(default_factory=FrozenDict)


__all__ = [
    "MAX_REVISION",
    "FrozenModel",
    "Skill",
    "SkillBundle",
    "SkillCapability",
    "SkillDependency",
    "SkillGovernance",
    "SkillLifecycle",
    "SkillLifecycleState",
    "SkillMetadata",
    "SkillOrigin",
    "SkillProvenance",
    "SkillReference",
]
