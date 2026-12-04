"""Record and explain the AGXAI evidence of governed Skill operations.

AGXAI evidence is mandatory: every governed operation records evidence and a
decision linked to it. This example injects a strict runtime whose plugin keeps
the artifacts in memory; production deployments use a plugin that persists them.
"""

import asyncio

from _shared import SampleGenerator, show
from agxai import ExplanationRequest, FailureMode, XAIConfig, XAIRuntime

from skill_manager import (
    BuildBundleRequest,
    GenerateSkillRequest,
    InMemorySkillEvidence,
    SkillManager,
    SkillManagerSetup,
)


async def main() -> None:
    evidence = InMemorySkillEvidence()
    runtime = XAIRuntime(
        XAIConfig(failure_mode=FailureMode.STRICT),
        application_id="xai-example",
        plugins=(evidence,),
    )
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
        show("Evidence artifacts kept", len(evidence.artifacts))
    finally:
        await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
