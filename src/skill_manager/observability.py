"""Provider-neutral observability events for the Skill domain."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime, Field, StrictBool, StrictInt, StrictStr

from skill_manager._frozen import FREEZE, NO_SECRET_KEYS, FrozenDict
from skill_manager._types import Key
from skill_manager.models import FrozenModel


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


__all__ = [
    "NoOpSkillObservabilitySink",
    "SkillObservabilityEvent",
    "SkillObservabilitySink",
    "SkillObservabilityValue",
]
