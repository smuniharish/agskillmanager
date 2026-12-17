"""Framework-agnostic contract for agent Skill generation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Annotated, Any

from feedback_manager import ExecutionContext
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from skill_manager._frozen import FrozenDict, SafeJson
from skill_manager.models import Skill


class SkillFeedback(BaseModel):
    """One rejection recorded against a parent Skill revision.

    Payload and metadata are immutable JSON without credential-like keys.

    Attributes:
        feedback_id: The feedback-manager event ID.
        payload: The rejection payload, including the reviewer's ``feedback`` text.
        metadata: The event metadata, including the reviewer's metadata.
        created_at: When the rejection was submitted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    feedback_id: str
    payload: SafeJson = Field(default_factory=FrozenDict)
    metadata: SafeJson = Field(default_factory=FrozenDict)
    created_at: AwareDatetime


class SkillGenerationRequest(BaseModel):
    """Everything a `SkillGenerator` receives for one generation.

    Attributes:
        input: The caller's task description, prompt or structured input.
        parent: The rejected revision being improved, if any. The manager
            omits reviewer attribution and decision reasons from this copy.
        feedback: Rejections of ``parent`` recorded in the tenant of
            ``execution_context`` (unscoped ones without a tenant), newest first.
        execution_context: The caller's agent run context, if any.
    """

    model_config = ConfigDict(
        frozen=True, extra="forbid", arbitrary_types_allowed=True, hide_input_in_errors=True
    )

    input: Any
    parent: Skill | None = None
    feedback: Annotated[tuple[SkillFeedback, ...], Field(max_length=1000)] = ()
    execution_context: ExecutionContext | None = None


class SkillGenerator(ABC):
    """Extension point that turns a request into a candidate Skill.

    Implement it with any model, agent framework or rule engine.
    `SkillManager.generate_skill` stamps a new ID, agent provenance, lineage
    and the lifecycle state on the result, then validates and registers it, so
    a generator only needs to produce the Skill content. Generated Skills are
    never approved implicitly. With the ``langchain`` extra,
    `skill_manager.integrations.langchain.XStructuredSkillGenerator` wraps any
    LangChain chat model.

    Example:
        ```python
        class TemplateGenerator(SkillGenerator):
            async def generate(self, request):
                return Skill(
                    metadata=SkillMetadata(name="echo", version="1.0.0", description="Echo."),
                    instructions=(f"Repeat: {request.input}",),
                )
        ```
    """

    @property
    def name(self) -> str:
        """Return the provenance source recorded on generated Skills.

        It must be a single line of at most 2048 characters without URL credentials.
        """
        return type(self).__name__

    @abstractmethod
    async def generate(self, request: SkillGenerationRequest) -> Skill:
        """Return one candidate Skill.

        Raises:
            SkillGenerationError: If no valid Skill can be produced.
        """


__all__ = ["SkillFeedback", "SkillGenerationRequest", "SkillGenerator"]
