"""Adapt any LangChain Embeddings implementation to semantic Skill discovery."""

import asyncio

from _shared import sample_skill, show
from langchain_core.embeddings import DeterministicFakeEmbedding
from retrievalloom import Components, EngineSetup

from skill_manager import (
    DiscoverSkillsRequest,
    RegisterSkillRequest,
    RetrievalLoomDiscoveryConfig,
    RetrievalLoomDiscoveryProvider,
    SkillManager,
    SkillManagerSetup,
)
from skill_manager.integrations.langchain import LangChainEmbeddingConfig, LangChainEmbeddingModel


async def main() -> None:
    embedding = LangChainEmbeddingModel(
        LangChainEmbeddingConfig(embeddings=DeterministicFakeEmbedding(size=32), dimensions=32)
    )
    discovery = RetrievalLoomDiscoveryProvider(
        RetrievalLoomDiscoveryConfig(setup=EngineSetup(components=Components(embedding=embedding)))
    )
    try:
        async with SkillManager(SkillManagerSetup(discovery=discovery)) as manager:
            await manager.register_skill(RegisterSkillRequest(skill=sample_skill()))
            matches = await manager.discover(
                DiscoverSkillsRequest(query="summarize ticket", top_k=1)
            )
            show("LangChain embeddings", [s.metadata.name for s in matches])
    finally:
        await discovery.aclose()


if __name__ == "__main__":
    asyncio.run(main())
