"""A complete, copyable source; replace dictionary operations for your backend."""

from __future__ import annotations

from skill_manager import (
    Skill,
    SkillRef,
    SkillSource,
    SkillSourceError,
    SkillSourceSnapshot,
    dump_skill_yaml,
)


class MemorySkillSource(SkillSource):
    """Store one YAML document per Skill ID.

    A real backend must report unreadable documents in ``SkillSourceSnapshot.errors``
    instead of failing the whole load, write documents atomically, and translate
    backend errors into `SkillSourceError` with the cause chained and no secrets
    in the message.
    """

    def __init__(self, source_id: str = "custom") -> None:
        if not source_id.strip():
            raise ValueError("source_id must not be blank")
        self._id = source_id
        self._documents: dict[str, str] = {}

    @property
    def source_id(self) -> str:
        return self._id

    async def load(self) -> SkillSourceSnapshot:
        documents: dict[str, str] = {}
        errors: dict[str, str] = {}
        for locator, document in self._documents.items():
            if isinstance(document, str):
                documents[locator] = document
            else:  # A real backend reports per-document read failures here.
                errors[locator] = "document is not text"
        return SkillSourceSnapshot(documents=documents, errors=errors)

    async def save(self, skill: Skill) -> None:
        try:
            self._documents[skill.skill_id] = dump_skill_yaml(skill)
        except Exception as error:
            raise SkillSourceError(f"cannot persist Skill {skill.skill_id!r}") from error

    async def delete(self, ref: SkillRef) -> None:
        self._documents.pop(ref.skill_id, None)
