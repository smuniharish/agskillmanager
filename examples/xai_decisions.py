"""Collect and explain Skill generation and bundle decisions with agxai."""

import asyncio

from _shared import SampleGenerator, show
from agxai import ExplanationRequest, XAIRuntime

from skill_manager import BuildBundleRequest, GenerateSkillRequest, SkillManager, SkillManagerSetup


async def main() -> None:
    runtime = XAIRuntime()
    try:
        with runtime.collect_runs() as runs:
            async with SkillManager(SkillManagerSetup(xai_runtime=runtime)) as manager:
                skill = await manager.generate_skill(
                    GenerateSkillRequest(generator=SampleGenerator(), input="Summarize safely")
                )
                await manager.build_bundle(BuildBundleRequest(skills=(skill,)))
        for run in runs:
            for decision in run.decisions:
                explanation = await runtime.explain_decision(
                    ExplanationRequest(decision_id=decision.id), run=run
                )
                show("Decision explanation", explanation.model_dump(mode="json"))
    finally:
        await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
