from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding, Embeddings
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError
from retrievalloom import Components, EngineSetup
from xstructured import ParserConfig, RepairConfig, XStructuredError

from skill_manager import (
    DiscoverSkillsRequest,
    OptionalDependencyError,
    RetrievalLoomDiscoveryConfig,
    RetrievalLoomDiscoveryProvider,
    Skill,
    SkillDiscoveryError,
    SkillFeedback,
    SkillGenerationError,
    SkillGenerationRequest,
    _optional,
)
from skill_manager.integrations.langchain import (
    LangChainEmbeddingConfig,
    LangChainEmbeddingModel,
    XStructuredSkillGenerator,
    XStructuredSkillGeneratorConfig,
)
from skill_manager.requests import IndexSkillsRequest
from tests.helpers import make_skill

DRAFT_FIELDS = {"metadata", "instructions", "dependencies", "capabilities", "resources", "prompts"}


def draft_json(skill: Skill) -> str:
    return skill.model_dump_json(include=DRAFT_FIELDS)


def generator_for(answer: str, **values: Any) -> XStructuredSkillGenerator:
    runnable = RunnableLambda(lambda _: f"<xstructured>{answer}</xstructured>")
    return XStructuredSkillGenerator(XStructuredSkillGeneratorConfig(runnable=runnable, **values))


async def test_langchain_embedding_model_powers_semantic_discovery() -> None:
    embeddings = DeterministicFakeEmbedding(size=8)
    with pytest.raises(ValidationError, match="dimensions"):
        LangChainEmbeddingConfig(embeddings=embeddings, dimensions=0)  # pyrefly: ignore[bad-argument-type]
    named = LangChainEmbeddingModel(
        LangChainEmbeddingConfig(
            embeddings=embeddings, dimensions=8, model_identity="fake-8", version="2"
        )
    )
    assert named.info.fingerprint.model_identity == "fake-8"
    model = LangChainEmbeddingModel(LangChainEmbeddingConfig(embeddings=embeddings, dimensions=8))
    assert model.info.fingerprint.model_identity == "DeterministicFakeEmbedding"
    provider = RetrievalLoomDiscoveryProvider(
        RetrievalLoomDiscoveryConfig(setup=EngineSetup(components=Components(embedding=model)))
    )
    skills = (make_skill("alpha"), make_skill("beta"))
    try:
        await provider.index(IndexSkillsRequest(skills=skills))
        matches = await provider.discover(DiscoverSkillsRequest(query="zzqx", top_k=2))
    finally:
        await provider.aclose()
    assert {skill.metadata.name for skill in matches} <= {"alpha", "beta"}
    assert matches


async def test_generation_and_revision_inputs() -> None:
    skill = make_skill()
    generator = generator_for(draft_json(skill))
    assert generator.name == "xstructured"
    assert generator_for("", name="drafts").name == "drafts"
    generated = await generator.generate(SkillGenerationRequest(input="write a skill"))
    assert generated.model_dump(include=DRAFT_FIELDS) == skill.model_dump(include=DRAFT_FIELDS)
    assert generated.skill_id != skill.skill_id
    feedback = SkillFeedback(
        feedback_id="review",
        payload={"feedback": "make it safer"},
        metadata={"reviewer": "test"},
        created_at=datetime.now(UTC),
    )
    for value in ("revise", {"task": "revise"}):
        request = SkillGenerationRequest(input=value, parent=skill, feedback=(feedback,))
        enriched = generator._input(request)
        if isinstance(enriched, dict):
            assert enriched["parent_skill"]["skill_id"] == skill.skill_id
            assert enriched["previous_skill_feedback"][0]["feedback"] == dict(feedback.payload)
        else:
            assert "Reviewer feedback" in enriched
            assert "make it safer" in enriched


async def test_model_authored_identity_and_invalid_skills_are_refused() -> None:
    skill = make_skill()
    for answer in (
        skill.model_dump_json(),
        draft_json(skill).replace('"instructions":[', '"instructions":["   ",'),
    ):
        generator = generator_for(answer)
        with pytest.raises(SkillGenerationError, match="could not extract"):
            await generator.generate(SkillGenerationRequest(input="x"))


async def test_invalid_structured_result(monkeypatch: pytest.MonkeyPatch) -> None:
    generator = generator_for("")
    monkeypatch.setattr(
        generator,
        "_structured",
        SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(structured=None))),
    )
    with pytest.raises(SkillGenerationError, match="not a valid Skill"):
        await generator.generate(SkillGenerationRequest(input="x"))
    generator._structured.ainvoke.side_effect = XStructuredError("invalid")
    with pytest.raises(SkillGenerationError, match="could not extract"):
        await generator.generate(SkillGenerationRequest(input="x"))


async def test_xstructured_options_are_forwarded_and_reserved_ones_refused() -> None:
    prompts: list[object] = []
    skill = make_skill()

    def answer(prompt: object) -> str:
        prompts.append(prompt)
        return f"<xstructured>{draft_json(skill)}</xstructured>"

    generator = XStructuredSkillGenerator(
        XStructuredSkillGeneratorConfig(
            runnable=RunnableLambda(answer),
            options={"inject_instructions": False, "parser_config": None},
        )
    )
    await generator.generate(SkillGenerationRequest(input="write a skill"))
    assert prompts == ["write a skill"]
    for reserved in ("schema", "parser"):
        with pytest.raises(ValidationError, match=reserved):
            XStructuredSkillGeneratorConfig(
                runnable=RunnableLambda(answer), options={reserved: dict}
            )


async def test_xstructured_repairs_an_output_missing_its_required_envelope() -> None:
    skill = make_skill()
    answer = draft_json(skill)
    repair_inputs: list[object] = []

    def repair(prompt: object) -> str:
        repair_inputs.append(prompt)
        return f"<xstructured>{answer}</xstructured>"

    generator = XStructuredSkillGenerator(
        XStructuredSkillGeneratorConfig(
            runnable=RunnableLambda(lambda _: answer),
            repair=RunnableLambda(repair),
            options={
                "parser_config": ParserConfig(require_envelope=True),
                "repair_config": RepairConfig(max_attempts=1),
            },
        )
    )
    repaired = await generator.generate(SkillGenerationRequest(input="write a skill"))
    assert len(repair_inputs) == 1
    assert repaired.model_dump(include=DRAFT_FIELDS) == skill.model_dump(include=DRAFT_FIELDS)


class ScriptedEmbeddings(Embeddings):
    """Return fixed answers so the adapter's checks can be exercised."""

    def __init__(self, documents: Any = None, query: Any = None) -> None:
        self.documents = documents
        self.query = query
        self.calls = 0

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return self.documents

    def embed_query(self, text: str) -> list[float]:
        return self.query


def adapter(embeddings: Embeddings, dimensions: int = 2) -> LangChainEmbeddingModel:
    return LangChainEmbeddingModel(
        LangChainEmbeddingConfig(embeddings=embeddings, dimensions=dimensions)
    )


def test_configs_require_langchain_objects() -> None:
    with pytest.raises(ValidationError, match="must be a LangChain Embeddings"):
        LangChainEmbeddingConfig(embeddings=object(), dimensions=2)
    with pytest.raises(ValidationError, match="runnable must be a LangChain Runnable"):
        XStructuredSkillGeneratorConfig(runnable=lambda _: "")
    with pytest.raises(ValidationError, match="repair must be a LangChain Runnable"):
        XStructuredSkillGeneratorConfig(runnable=RunnableLambda(str), repair="fix")
    config = XStructuredSkillGeneratorConfig(
        runnable=RunnableLambda(str), repair=RunnableLambda(str)
    )
    assert XStructuredSkillGenerator(config).name == "xstructured"
    with pytest.raises(TypeError):
        config.options["schema"] = dict  # pyrefly: ignore[unsupported-operation]


async def test_embedding_answers_are_validated() -> None:
    empty = ScriptedEmbeddings()
    assert await adapter(empty).embed_documents([]) == []
    assert empty.calls == 0
    good = adapter(ScriptedEmbeddings(documents=[[1, 2.5]], query=(0, 1)))
    assert await good.embed_documents(["a"]) == [[1.0, 2.5]]
    assert await good.embed_query("a") == [0.0, 1.0]
    assert good.dimensions == 2
    for documents in ([[1.0, 2.0]] * 2, ((1.0, 2.0),), None):
        with pytest.raises(SkillDiscoveryError, match="one vector per text"):
            await adapter(ScriptedEmbeddings(documents=documents)).embed_documents(["a"])
    cases = [
        ([1.0], "dimensions"),
        ("ab", "dimensions"),
        ([1.0, float("nan")], "non-finite"),
        ([float("inf"), 1.0], "non-finite"),
        ([True, 1.0], "non-numeric"),
        ([1.0, "2"], "non-numeric"),
    ]
    for query, message in cases:
        with pytest.raises(SkillDiscoveryError, match=message):
            await adapter(ScriptedEmbeddings(query=query)).embed_query("a")


def test_optional_import_explains_what_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _optional.optional_import("json", "none").dumps([]) == "[]"

    def missing(name: str) -> None:
        raise ModuleNotFoundError(f"No module named {name!r}", name=name)

    monkeypatch.setattr(_optional, "import_module", lambda module: missing(module))
    with pytest.raises(OptionalDependencyError, match=r"requires the 'otel' extra"):
        _optional.optional_import("opentelemetry.trace", "otel")
    monkeypatch.setattr(_optional, "import_module", lambda module: missing("opentelemetry"))
    with pytest.raises(OptionalDependencyError, match=r"requires the 'otel' extra"):
        _optional.optional_import("opentelemetry.trace", "otel")
    monkeypatch.setattr(_optional, "import_module", lambda module: missing("wrapt"))
    with pytest.raises(OptionalDependencyError, match=r"its dependency 'wrapt' is missing"):
        _optional.optional_import("opentelemetry.trace", "otel")

    def unnamed(module: str) -> None:
        raise ModuleNotFoundError("unknown")

    monkeypatch.setattr(_optional, "import_module", unnamed)
    with pytest.raises(OptionalDependencyError, match="its dependency '' is missing"):
        _optional.optional_import("opentelemetry.trace", "otel")

    def broken(module: str) -> None:
        raise ImportError("circular import")

    monkeypatch.setattr(_optional, "import_module", broken)
    with pytest.raises(ImportError, match="circular import"):
        _optional.optional_import("opentelemetry.trace", "otel")
