"""Provider-neutral observability events for the Skill domain."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

from agxai import XAIPlugin
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
)

from skill_manager._frozen import FREEZE, NO_SECRET_KEYS, FrozenDict
from skill_manager._types import Key
from skill_manager.models import FrozenModel

if TYPE_CHECKING:
    from agxai import SemanticArtifact


def _finite(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError("attribute values must be finite")
    return value


type SkillObservabilityValue = (
    StrictBool
    | StrictInt
    | Annotated[float, AfterValidator(_finite)]
    | Annotated[StrictStr, Field(max_length=4096)]
)


class SkillObservabilityEvent(FrozenModel):
    """One sanitized Skill lifecycle event.

    Attributes:
        name: Dotted lowercase event name, for example ``skill.registered``.
        occurred_at: Timezone-aware time the event happened.
        attributes: Up to 64 scalar attributes without credential-like keys.
    """

    name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$", max_length=128)]
    occurred_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    attributes: Annotated[
        Mapping[Key, SkillObservabilityValue], Field(max_length=64), NO_SECRET_KEYS, FREEZE
    ] = Field(default_factory=FrozenDict)


class SkillObservabilitySink(ABC):
    """Application-owned destination for Skill lifecycle telemetry.

    `SkillManager` awaits `emit` after each lifecycle operation. A failing sink
    never interrupts the operation; the event name and error type are kept on
    `SkillManager.observability_errors`.

    Example:
        ```python
        class LoggingSink(SkillObservabilitySink):
            async def emit(self, event):
                logger.info(event.name, extra=dict(event.attributes))
        ```
    """

    @abstractmethod
    async def emit(self, event: SkillObservabilityEvent) -> None:
        """Deliver one event."""

    async def aclose(self) -> None:  # noqa: B027 - optional hook with a no-op default
        """Flush and release resources; the default does nothing."""


class NoOpSkillObservabilitySink(SkillObservabilitySink):
    """Default sink that performs no I/O."""

    async def emit(self, event: SkillObservabilityEvent) -> None:
        """Discard the event."""
        del event


class InMemorySkillEvidenceConfig(BaseModel):
    """Configuration of `InMemorySkillEvidence`.

    Attributes:
        max_artifacts: Artifacts kept; the oldest are dropped beyond it and
            counted in `InMemorySkillEvidence.dropped`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_artifacts: StrictInt = Field(default=10_000, ge=1)


class InMemorySkillEvidence(XAIPlugin):
    """AGXAI plugin that keeps semantic artifacts in process memory.

    It is the evidence store of the AGXAI runtime `SkillManager` creates when
    no ``xai_runtime`` is configured. Its evidence is **not durable**: it is
    lost when the process exits, and beyond ``max_artifacts`` the oldest
    artifacts are dropped. Production deployments that need durable
    provenance configure an `XAIRuntime` with a plugin that persists
    artifacts.

    Args:
        config: Capacity; the defaults when omitted.
    """

    def __init__(self, config: InMemorySkillEvidenceConfig | None = None) -> None:
        self._config = config if config is not None else InMemorySkillEvidenceConfig()
        self._artifacts: deque[SemanticArtifact] = deque(maxlen=self._config.max_artifacts)
        self._dropped = 0

    @property
    def artifacts(self) -> tuple[SemanticArtifact, ...]:
        """Return the kept artifacts, oldest first."""
        return tuple(self._artifacts)

    @property
    def dropped(self) -> int:
        """Return how many artifacts were dropped to respect ``max_artifacts``."""
        return self._dropped

    async def record(self, artifact: SemanticArtifact) -> None:
        """Keep one artifact, dropping the oldest when full."""
        if len(self._artifacts) == self._config.max_artifacts:
            self._dropped += 1
        self._artifacts.append(artifact)


__all__ = [
    "InMemorySkillEvidence",
    "InMemorySkillEvidenceConfig",
    "NoOpSkillObservabilitySink",
    "SkillObservabilityEvent",
    "SkillObservabilitySink",
    "SkillObservabilityValue",
]
