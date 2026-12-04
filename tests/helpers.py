"""Skill factories and ABC-based fakes shared by the test suite."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from feedback_manager import FeedbackManager
from mcp_capability_router import Capability, CapabilityType, MCPRuntime, RetrieveRequest
from retrievalloom.contracts.component import ComponentInfo, make_info
from retrievalloom.contracts.models import EmbeddingModelABC

from skill_manager import (
    InMemorySkillRegistry,
    Skill,
    SkillCapability,
    SkillDependency,
    SkillGenerationRequest,
    SkillGenerator,
    SkillGovernance,
    SkillLifecycle,
    SkillLifecycleState,
    SkillMetadata,
    SkillObservabilityEvent,
    SkillObservabilitySink,
    SkillOrigin,
    SkillProvenance,
    SkillRegistry,
    SkillSource,
    SkillSourceSnapshot,
    StoredSkillDocument,
    dump_skill_yaml,
)
from skill_manager._boundary import public_locator

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from feedback_manager import (
        CloseFeedbackRequest,
        FeedbackEvent,
        FeedbackIdRequest,
        FeedbackQuery,
        SubmitFeedbackRequest,
    )

    from skill_manager import (
        DeleteSkillDocumentRequest,
        LifecycleTransition,
        SaveSkillDocumentRequest,
        SkillLookup,
        SkillQuery,
        SkillRef,
    )

REJECTION_EVENT = "00000000-0000-4000-8000-000000000001"


def memory_key(locator: str, source_id: str = "memory") -> str:
    """Return the public ``source_errors`` key of a custom source document."""
    return f"{source_id}:{public_locator(locator)}"


def make_skill(
    name: str = "summarize-ticket",
    version: str = "1.0.0",
    *,
    description: str | None = None,
    instructions: Sequence[str] = (),
    dependencies: Sequence[SkillDependency] = (),
    capabilities: Sequence[str] = (),
    tags: Sequence[str] = (),
    prompts: Mapping[str, str] | None = None,
    state: SkillLifecycleState = SkillLifecycleState.ACTIVE,
    origin: SkillOrigin = SkillOrigin.HUMAN,
    **values: Any,
) -> Skill:
    governance = values.pop(
        "governance",
        SkillGovernance(
            rejection_event_id=REJECTION_EVENT if state is SkillLifecycleState.REJECTED else None
        ),
    )
    return Skill(
        metadata=SkillMetadata(
            name=name,
            version=version,
            description=description or f"{name.replace('-', ' ').capitalize()}.",
            tags=tuple(tags),
        ),
        instructions=tuple(instructions) or (f"Apply the {name} procedure.",),
        dependencies=tuple(dependencies),
        capabilities=tuple(SkillCapability(name=item) for item in capabilities),
        prompts=dict(prompts or {}),
        lifecycle=SkillLifecycle(state=state),
        governance=governance,
        provenance=SkillProvenance(origin=origin),
        **values,
    )


def capability(name: str, capability_id: str | None = None) -> Capability:
    return Capability(
        capability_id=capability_id or f"tools:{name}",
        server_id="tools",
        type=CapabilityType.TOOL,
        name=name,
    )


class Script:
    """Per-operation failures: a persistent error, or a queue consumed one call at a time.

    A queued ``None`` lets that call succeed. `pause` blocks the next call of an
    operation until it is released, so a test can cancel or race it there.
    """

    def __init__(self) -> None:
        self.always: dict[str, BaseException] = {}
        self.queued: dict[str, list[BaseException | None]] = {}
        self.paused: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}
        self.calls: list[str] = []

    def fail(self, operation: str, *outcomes: BaseException | None) -> None:
        self.queued.setdefault(operation, []).extend(outcomes)

    def pause(self, operation: str) -> tuple[asyncio.Event, asyncio.Event]:
        """Return ``(reached, release)`` events for the next call of ``operation``."""
        gate = asyncio.Event(), asyncio.Event()
        self.paused[operation] = gate
        return gate

    async def enter(self, operation: str) -> None:
        gate = self.paused.pop(operation, None)
        if gate is not None:
            gate[0].set()
            await gate[1].wait()
        self.check(operation)

    def check(self, operation: str) -> None:
        self.calls.append(operation)
        queue = self.queued.get(operation)
        if queue:
            outcome = queue.pop(0)
            if outcome is not None:
                raise outcome
            return
        error = self.always.get(operation)
        if error is not None:
            raise error


class MemorySource(SkillSource):
    """A dictionary-backed source, keyed by locator, whose operations can be made to fail.

    New Skills are stored under their Skill ID; a Skill already stored under another
    locator is rewritten in place. Script ``save`` or ``delete`` to fail before the
    write, and ``saved`` or ``deleted`` to fail after it was applied.
    """

    def __init__(
        self, source_id: str = "memory", *, documents: Mapping[str, str] | None = None
    ) -> None:
        self._source_id = source_id
        self.documents: dict[str, str] = dict(documents or {})
        self.errors: dict[str, str] = {}
        self.script = Script()
        self.closed = False

    @property
    def source_id(self) -> str:
        return self._source_id

    def _locator(self, skill_id: str) -> str:
        for locator, text in self.documents.items():
            if f"skill_id: {skill_id}" in text:
                return locator
        return skill_id

    def put(self, skill: Skill, locator: str | None = None) -> None:
        self.documents[locator or skill.skill_id] = dump_skill_yaml(skill)

    async def load(self) -> SkillSourceSnapshot:
        await self.script.enter("load")
        return SkillSourceSnapshot(documents=self.documents, errors=self.errors)

    async def read(self, ref: SkillRef) -> str | None:
        await self.script.enter("read")
        return self.documents.get(self._locator(ref.skill_id))

    async def save(self, request: SaveSkillDocumentRequest) -> None:
        await self.script.enter("save")
        locator = self._locator(request.skill_id)
        if request.plan(StoredSkillDocument(content=self.documents.get(locator))):
            self.documents[locator] = request.document
        await self.script.enter("saved")

    async def delete(self, request: DeleteSkillDocumentRequest) -> None:
        await self.script.enter("delete")
        locator = self._locator(request.skill_id)
        if request.plan(StoredSkillDocument(content=self.documents.get(locator))):
            del self.documents[locator]
        await self.script.enter("deleted")

    async def aclose(self) -> None:
        self.closed = True


class FlakyRegistry(SkillRegistry):
    """An `InMemorySkillRegistry` wrapper with scripted failures and a ``get`` barrier."""

    def __init__(self, inner: SkillRegistry | None = None) -> None:
        self.inner = inner if inner is not None else InMemorySkillRegistry()
        self.script = Script()
        self.get_barrier: int = 0
        self._arrived = 0
        self._everyone = asyncio.Event()
        self.closed = False

    async def _gate(self) -> None:
        if not self.get_barrier:
            return
        self._arrived += 1
        if self._arrived >= self.get_barrier:
            self.get_barrier = 0
            self._everyone.set()
        await self._everyone.wait()

    async def put(self, skill: Skill) -> None:
        await self.script.enter("put")
        await self.inner.put(skill)
        await self.script.enter("put:after")

    async def check_put(self, skill: Skill) -> None:
        await self.script.enter("check_put")
        await self.inner.check_put(skill)

    async def get(self, ref: SkillRef) -> Skill:
        await self.script.enter("get")
        skill = await self.inner.get(ref)
        await self._gate()
        return skill

    async def by_name(self, lookup: SkillLookup) -> Skill:
        return await self.inner.by_name(lookup)

    async def all(self, query: SkillQuery) -> tuple[Skill, ...]:
        await self.script.enter("all")
        return await self.inner.all(query)

    async def remove(self, skill: Skill) -> None:
        await self.script.enter("remove")
        await self.inner.remove(skill)
        await self.script.enter("remove:after")

    async def replace_lifecycle(self, transition: LifecycleTransition) -> None:
        await self.script.enter("replace_lifecycle")
        await self.inner.replace_lifecycle(transition)
        await self.script.enter("replace_lifecycle:after")

    async def aclose(self) -> None:
        self.closed = True


class FlakyFeedback(FeedbackManager):
    """An in-memory `FeedbackManager` with scripted failures per operation."""

    def __init__(self) -> None:
        super().__init__()
        self.script = Script()
        self.closed = False

    async def submit(self, request: SubmitFeedbackRequest) -> FeedbackEvent:
        await self.script.enter("submit")
        return await super().submit(request)

    async def acknowledge(self, request: FeedbackIdRequest) -> FeedbackEvent:
        await self.script.enter("acknowledge")
        return await super().acknowledge(request)

    async def mark_handled(self, request: FeedbackIdRequest) -> FeedbackEvent:
        await self.script.enter("mark_handled")
        return await super().mark_handled(request)

    async def cancel(self, request: CloseFeedbackRequest) -> FeedbackEvent:
        await self.script.enter("cancel")
        return await super().cancel(request)

    async def query(self, query: FeedbackQuery | None = None) -> Sequence[FeedbackEvent]:
        await self.script.enter("query")
        return await super().query(query)

    async def resolve(self, request: CloseFeedbackRequest) -> FeedbackEvent:
        await self.script.enter("resolve")
        event = await super().resolve(request)
        await self.script.enter("resolve:after")
        return event

    async def reject(self, request: CloseFeedbackRequest) -> FeedbackEvent:
        await self.script.enter("reject")
        event = await super().reject(request)
        await self.script.enter("reject:after")
        return event

    async def get(self, request: FeedbackIdRequest) -> FeedbackEvent | None:
        await self.script.enter("get")
        return await super().get(request)

    async def aclose(self) -> None:
        self.closed = True
        await super().aclose()


class RecordingSink(SkillObservabilitySink):
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[SkillObservabilityEvent] = []
        self.fail = fail

    async def emit(self, event: SkillObservabilityEvent) -> None:
        if self.fail:
            raise RuntimeError("sink unavailable")
        self.events.append(event)

    def names(self) -> list[str]:
        return [event.name for event in self.events]


class StaticGenerator(SkillGenerator):
    """Return a fixed Skill and remember every request."""

    def __init__(self, skill: Any) -> None:
        self.skill = skill
        self.requests: list[SkillGenerationRequest] = []

    async def generate(self, request: SkillGenerationRequest) -> Skill:
        self.requests.append(request)
        return self.skill


class KeywordEmbeddingModel(EmbeddingModelABC):
    """Embed text as counts of a fixed vocabulary, so similarity is predictable."""

    def __init__(self, vocabulary: Sequence[str] = ("ticket", "invoice", "deploy")) -> None:
        self.vocabulary = tuple(vocabulary)
        self._info = make_info(
            component="embedding",
            implementation="keyword-test",
            version="1",
            model_identity="keyword-" + "-".join(self.vocabulary),
            dimensions=len(self.vocabulary),
        )

    @property
    def info(self) -> ComponentInfo:
        return self._info

    @property
    def dimensions(self) -> int:
        return len(self.vocabulary)

    def _vector(self, text: str) -> list[float]:
        lowered = text.lower()
        return [float(lowered.count(word)) + 0.01 for word in self.vocabulary]

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


class StaticMCPRuntime(MCPRuntime):
    """An MCPRuntime whose retrieval returns a fixed capability list.

    It records the most retrievals that were in flight at once.
    """

    def __init__(self, capabilities: Sequence[Capability] = (), *, error: Exception | None = None):
        super().__init__()
        self.capabilities = list(capabilities)
        self.error = error
        self.requests: list[RetrieveRequest] = []
        self.in_flight = 0
        self.max_in_flight = 0

    @property
    def queries(self) -> list[str]:
        return [request.query for request in self.requests]

    async def retrieve(self, request: RetrieveRequest) -> list[Capability]:
        self.requests.append(request)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            for _ in range(3):
                await asyncio.sleep(0)
            if self.error is not None:
                raise self.error
            return self.capabilities
        finally:
            self.in_flight -= 1
