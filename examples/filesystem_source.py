"""Write to multiple sources, reload them, persist the review queue and remove a Skill."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from _shared import SampleGenerator, sample_skill, show

from skill_manager import (
    FilesystemSkillSource,
    FilesystemSkillSourceConfig,
    GenerateSkillRequest,
    RegisterSkillRequest,
    RemoveSkillRequest,
    SkillLifecycleState,
    SkillManager,
    SkillManagerConfig,
    SkillManagerSetup,
    SkillQuery,
)

PENDING = SkillQuery(states=frozenset({SkillLifecycleState.PENDING_APPROVAL}))


async def main() -> None:
    with TemporaryDirectory() as directory:
        setup = SkillManagerSetup(
            config=SkillManagerConfig(require_human_approval=True),
            sources=(
                FilesystemSkillSource(
                    FilesystemSkillSourceConfig(
                        root=Path(directory) / "team",
                        source_id="team",
                        max_document_bytes=250_000,
                        max_documents=1_000,
                    )
                ),
                FilesystemSkillSource(
                    FilesystemSkillSourceConfig(root=Path(directory) / "shared", source_id="shared")
                ),
            ),
        )
        async with SkillManager(setup) as manager:
            await manager.register_skill(
                RegisterSkillRequest(skill=sample_skill(), source_id="team")
            )
            privacy = await manager.register_skill(
                RegisterSkillRequest(skill=sample_skill("privacy"), source_id="shared")
            )
            # Pending agent Skills are written to the source, so the review queue survives restarts.
            await manager.generate_skill(
                GenerateSkillRequest(
                    generator=SampleGenerator(), input="Draft a Skill", source_id="team"
                )
            )
        async with SkillManager(setup) as manager:
            show(
                "Reloaded catalog",
                sorted(item.metadata.name for item in await manager.list_skills(SkillQuery())),
            )
            show("Persisted review queue", len(await manager.list_skills(PENDING)))
            await manager.remove_skill(RemoveSkillRequest(skill_id=privacy.skill_id))
            show(
                "After removal",
                sorted(item.metadata.name for item in await manager.list_skills(SkillQuery())),
            )
            show("Source errors", dict(manager.source_errors))


if __name__ == "__main__":
    asyncio.run(main())
