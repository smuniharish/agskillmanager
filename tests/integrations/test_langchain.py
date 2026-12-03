from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError
from retrievalloom import Components, EngineSetup
from xstructured import XStructuredError

from skill_manager import (
    DiscoverSkillsRequest,
    RetrievalLoomDiscoveryConfig,
    RetrievalLoomDiscoveryProvider,
    Skill,
    SkillFeedback,
    SkillGenerationError,
    SkillGenerationRequest,
)
from skill_manager.integrations.langchain import (
    LangChainEmbeddingConfig,
    LangChainEmbeddingModel,
    XStructuredSkillGenerator,
    XStructuredSkillGeneratorConfig,
)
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
    skills = [make_skill("alpha"), make_skill("beta")]
    try:
        await provider.index(skills)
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
            runnable=RunnableLambda(answer), options={"inject_instructions": False}
        )
    )
    await generator.generate(SkillGenerationRequest(input="write a skill"))
    assert prompts == ["write a skill"]
    with pytest.raises(ValidationError, match="schema"):
        XStructuredSkillGeneratorConfig(runnable=RunnableLambda(answer), options={"schema": dict})
