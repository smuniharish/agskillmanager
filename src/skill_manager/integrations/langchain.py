"""LangChain integration: xstructured Skill generation and embeddings.

Install with ``pip install 'agskillmanager[langchain]'``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from retrievalloom.contracts.component import ComponentInfo, make_info
from retrievalloom.contracts.models import EmbeddingModelABC

from skill_manager._frozen import FREEZE, FrozenDict, thaw
from skill_manager._optional import optional_import
from skill_manager._types import Key, Label
from skill_manager.errors import SkillDiscoveryError, SkillGenerationError
from skill_manager.generation import SkillGenerationRequest, SkillGenerator
from skill_manager.models import (
    FrozenModel,
    Skill,
    SkillCapability,
    SkillDependency,
    SkillMetadata,
    SkillReference,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_xstructured = optional_import("xstructured", "langchain")
_Embeddings = optional_import("langchain_core.embeddings", "langchain").Embeddings
_Runnable = optional_import("langchain_core.runnables", "langchain").Runnable
_RESERVED_OPTIONS = frozenset(
    {"schema", "target", "multiple", "multiple_envelopes", "runnable", "repair", "parser"}
)
_PARSER_OPTIONS = ("envelope", "schema_options", "recovery", "decoder")


class _Config(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", arbitrary_types_allowed=True, hide_input_in_errors=True
    )


def _instance(value: Any, expected: type, label: str) -> Any:
    if not isinstance(value, expected):
        raise ValueError(f"{label} must be a LangChain {expected.__name__}")
    return value


class LangChainEmbeddingConfig(_Config):
    """The single input of `LangChainEmbeddingModel`.

    Attributes:
        embeddings: Any LangChain ``Embeddings`` implementation.
        dimensions: Length of every vector the embeddings return.
        model_identity: Stable model name; changing it makes RetrievalLoom
            build a new vector index. Defaults to the embeddings class name.
        version: Adapter version recorded in the RetrievalLoom fingerprint.
    """

    embeddings: Any
    dimensions: int = Field(ge=1)
    model_identity: Label | None = None
    version: Key = "1"

    @field_validator("embeddings")
    @classmethod
    def _embeddings(cls, value: Any) -> Any:
        return _instance(value, _Embeddings, "embeddings")


class XStructuredSkillGeneratorConfig(_Config):
    """The single input of `XStructuredSkillGenerator`.

    Attributes:
        runnable: The LangChain model or chain, for example ``ChatOpenAI(...)``.
        repair: Optional runnable that repairs invalid output.
        name: Provenance source recorded on generated Skills.
        options: Parser and runnable options from xstructured, such as
            ``parser_config``, ``repair_config``,
            ``schema_options``, ``envelope``, ``renderer`` or ``observer``;
            stored as a read-only mapping.
    """

    runnable: Any
    repair: Any = None
    name: Key = "xstructured"
    options: Mapping[str, Any] = Field(default_factory=lambda: MappingProxyType({}))

    @field_validator("runnable")
    @classmethod
    def _runnable(cls, value: Any) -> Any:
        return _instance(value, _Runnable, "runnable")

    @field_validator("repair")
    @classmethod
    def _repair(cls, value: Any) -> Any:
        return None if value is None else _instance(value, _Runnable, "repair")

    @field_validator("options")
    @classmethod
    def _no_reserved_options(cls, value: Mapping[str, Any]) -> Mapping[str, Any]:
        reserved = sorted(_RESERVED_OPTIONS & set(value))
        if reserved:
            raise ValueError(f"options may not set {reserved}; they are managed by the generator")
        return MappingProxyType(dict(value))


class LangChainEmbeddingModel(EmbeddingModelABC):
    """Adapt any LangChain ``Embeddings`` to a RetrievalLoom embedding model.

    Pass it as ``Components(embedding=...)`` in the RetrievalLoom ``EngineSetup``
    of `RetrievalLoomDiscoveryProvider`
    to add dense semantic search to Skill discovery. The adapter calls the
    asynchronous ``aembed_documents`` and ``aembed_query`` methods and checks
    that every answer holds one vector per text, of the configured dimensions,
    with finite values; a violation raises `SkillDiscoveryError`.

    Args:
        config: The embeddings, their dimensions and identity.
    """

    def __init__(self, config: LangChainEmbeddingConfig) -> None:
        self._embeddings = config.embeddings
        self._dimensions = config.dimensions
        self._info = make_info(
            component="embedding",
            implementation="langchain",
            version=config.version,
            model_identity=config.model_identity or type(config.embeddings).__name__,
            dimensions=config.dimensions,
        )

    @property
    def info(self) -> ComponentInfo:
        """Return the component identity RetrievalLoom fingerprints."""
        return self._info

    @property
    def dimensions(self) -> int:
        """Return the vector length."""
        return self._dimensions

    async def embed_documents(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        """Embed Skill documents."""
        if not texts:
            return []
        vectors = await self._embeddings.aembed_documents(list(texts))
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise SkillDiscoveryError("the embeddings did not return one vector per text")
        return [self._vector(vector) for vector in vectors]

    async def embed_query(self, text: str) -> Sequence[float]:
        """Embed a discovery query."""
        return self._vector(await self._embeddings.aembed_query(text))

    def _vector(self, vector: Any) -> list[float]:
        if not isinstance(vector, (list, tuple)) or len(vector) != self._dimensions:
            raise SkillDiscoveryError(
                f"the embeddings returned a vector without {self._dimensions} dimensions"
            )
        values: list[float] = []
        for value in vector:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SkillDiscoveryError("the embeddings returned a non-numeric value")
            if not math.isfinite(value):
                raise SkillDiscoveryError("the embeddings returned a non-finite value")
            values.append(float(value))
        return values


def _feedback_payload(request: SkillGenerationRequest) -> list[dict[str, Any]]:
    return [
        {
            "feedback": thaw(item.payload),
            "metadata": thaw(item.metadata),
            "created_at": item.created_at.isoformat(),
        }
        for item in request.feedback
    ]


class _SkillDraft(FrozenModel):
    """The model-authored part of a Skill.

    The ID, revision, provenance, lifecycle and governance belong to the
    manager, so the model is never asked to invent them.
    """

    metadata: SkillMetadata
    instructions: tuple[str, ...]
    dependencies: tuple[SkillDependency, ...] = ()
    capabilities: tuple[SkillCapability, ...] = ()
    resources: tuple[SkillReference, ...] = ()
    prompts: Annotated[Mapping[str, str], FREEZE] = Field(default_factory=FrozenDict)

    @model_validator(mode="after")
    def validate_as_skill(self) -> _SkillDraft:
        """Apply every Skill rule, so xstructured repair sees the violations."""
        self.to_skill()
        return self

    def to_skill(self) -> Skill:
        """Return a new Skill revision built from the draft."""
        return Skill(**dict(self))


class XStructuredSkillGenerator(SkillGenerator):
    """Generate a Skill from any LangChain runnable through xstructured.

    xstructured injects the authorable Skill fields (metadata, instructions,
    dependencies, capabilities, resources and prompts) into the prompt,
    extracts and validates the JSON answer, and optionally repairs it with
    ``repair``. The manager assigns the ID, revision and governance.
    When the request revises a rejected parent, the parent Skill and the
    reviewer feedback are added to the input: as ``parent_skill`` and
    ``previous_skill_feedback`` keys for mapping inputs, or as appended text
    otherwise. Model and transport errors propagate unchanged.

    Args:
        config: The runnable, repair runnable and xstructured options.
    """

    def __init__(self, config: XStructuredSkillGeneratorConfig) -> None:
        self._name = config.name
        options = dict(config.options)
        parser_options = {key: options.pop(key) for key in _PARSER_OPTIONS if key in options}
        parser_config = options.pop("parser_config", None)
        if parser_config is not None:
            parser_options["config"] = parser_config
        self._structured = _xstructured.with_xstructured_output(
            _xstructured.RunnableRequest(
                runnable=config.runnable,
                parser=_xstructured.ParserRequest(target=_SkillDraft, **parser_options),
                repair=config.repair,
                **options,
            )
        )

    @property
    def name(self) -> str:
        """Return the configured provenance source, ``xstructured`` by default."""
        return self._name

    async def generate(self, request: SkillGenerationRequest) -> Skill:
        """Run the structured runnable and return the extracted Skill."""
        try:
            result = await self._structured.ainvoke(self._input(request))
        except _xstructured.XStructuredError as error:
            raise SkillGenerationError("xstructured could not extract a valid Skill") from error
        if not isinstance(result.structured, _SkillDraft):
            raise SkillGenerationError("xstructured returned a value that is not a valid Skill")
        return result.structured.to_skill()

    @staticmethod
    def _input(request: SkillGenerationRequest) -> Any:
        if request.parent is None:
            return request.input
        parent = request.parent.model_dump(mode="json")
        feedback = _feedback_payload(request)
        if isinstance(request.input, Mapping):
            return {**request.input, "parent_skill": parent, "previous_skill_feedback": feedback}
        return (
            f"{request.input}\n\nRevise this rejected Skill:\n{json.dumps(parent)}"
            f"\n\nReviewer feedback:\n{json.dumps(feedback)}"
        )


__all__ = [
    "LangChainEmbeddingConfig",
    "LangChainEmbeddingModel",
    "XStructuredSkillGenerator",
    "XStructuredSkillGeneratorConfig",
]
