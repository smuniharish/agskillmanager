"""A complete, copyable source; replace dictionary operations for your backend."""

from __future__ import annotations

import asyncio

from skill_manager import (
    DeleteSkillDocumentRequest,
    SaveSkillDocumentRequest,
    SkillRef,
    SkillSource,
    SkillSourceSnapshot,
    SourceCapacityCheck,
    SourceLimits,
    StoredSkillDocument,
)


class MemorySkillSource(SkillSource):
    """Store one YAML document per Skill ID.

    A real backend must report unreadable documents in ``SkillSourceSnapshot.errors``
    instead of failing the whole load, decide every write with ``request.plan`` under
    a lock or transaction shared by every writer (including other processes), enforce
    its limits before writing, and translate backend errors into `SkillSourceError`
    with the cause chained and no secrets in the message.
    """

    def __init__(self, limits: SourceLimits | None = None, source_id: str = "custom") -> None:
        if not source_id.strip():
            raise ValueError("source_id must not be blank")
        self._id = source_id
        self._limits = limits or SourceLimits()
        self._documents: dict[str, str] = {}
        self._lock = asyncio.Lock()

    @property
    def source_id(self) -> str:
        return self._id

    async def load(self) -> SkillSourceSnapshot:
        return SkillSourceSnapshot(documents=dict(self._documents))

    async def read(self, ref: SkillRef) -> str | None:
        return self._documents.get(ref.skill_id)

    async def save(self, request: SaveSkillDocumentRequest) -> None:
        self._limits.check_size(request)
        async with self._lock:
            current = self._documents.get(request.skill_id)
            if not request.plan(StoredSkillDocument(content=current)):
                return
            if current is None:
                self._limits.check_capacity(
                    SourceCapacityCheck(
                        skill_id=request.skill_id, stored_documents=len(self._documents)
                    )
                )
            self._documents[request.skill_id] = request.document

    async def delete(self, request: DeleteSkillDocumentRequest) -> None:
        async with self._lock:
            if request.plan(StoredSkillDocument(content=self._documents.get(request.skill_id))):
                del self._documents[request.skill_id]
