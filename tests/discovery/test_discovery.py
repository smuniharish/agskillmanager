from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError
from retrievalloom import (
    Components,
    DeleteReport,
    DeleteRequest,
    DocumentInput,
    EngineSetup,
    IngestionRequest,
    IngestReport,
    RetrievalEngine,
    RetrievalExecutionConfig,
    RetrievalRequest,
    RetrievalResult,
    Scope,
    SourceDescriptor,
    TextRepresentation,
)

from skill_manager import (
    DEFAULT_SCOPE,
    DiscoverSkillsRequest,
    DiscoveryProvider,
    RegisterSkillRequest,
    RetrievalLoomDiscoveryConfig,
    RetrievalLoomDiscoveryProvider,
    Skill,
    SkillDiscoveryError,
    SkillDiscoveryFilters,
    SkillLifecycleState,
    SkillManager,
    SkillManagerSetup,
    skill_document,
)
from skill_manager.requests import IndexSkillsRequest
from tests.helpers import KeywordEmbeddingModel, make_skill

TICKET = make_skill(
    "summarize-ticket",
    description="Summarize a support ticket.",
    tags=("support",),
    capabilities=("tickets.read",),
)
INVOICE = make_skill("explain-invoice", description="Explain an invoice line.", tags=("billing",))
DEPLOY = make_skill("deploy-service", description="Deploy a service.", version="2.0.0")
PENDING = make_skill(
    "ticket-draft", description="Draft ticket.", state=SkillLifecycleState.PENDING_APPROVAL
)
CATALOG = (TICKET, INVOICE, DEPLOY, PENDING)


def ask(query: str, top_k: int = 5, **filters: str) -> DiscoverSkillsRequest:
    return DiscoverSkillsRequest(query=query, top_k=top_k, filters=SkillDiscoveryFilters(**filters))


def catalog(*skills: Skill) -> IndexSkillsRequest:
    return IndexSkillsRequest(skills=skills)


def provider_with(**values: Any) -> RetrievalLoomDiscoveryProvider:
    return RetrievalLoomDiscoveryProvider(RetrievalLoomDiscoveryConfig(**values))


def test_filters() -> None:
    assert ask("x").matches(TICKET)
    assert ask("x", tag="support", capability="tickets.read").matches(TICKET)
    assert ask("x", name="deploy-service", version="2.0.0").matches(DEPLOY)
    assert not ask("x", tag="billing").matches(TICKET)
    assert not ask("x").matches(PENDING)
    assert SkillDiscoveryFilters().matches(PENDING)
    with pytest.raises(ValidationError, match="owner"):
        SkillDiscoveryFilters(owner="me")  # pyrefly: ignore[unexpected-keyword]
    with pytest.raises(ValidationError, match="top_k"):
        DiscoverSkillsRequest(query="x", top_k=0)  # pyrefly: ignore[bad-argument-type]


def test_skill_document_includes_searchable_fields() -> None:
    document = skill_document(TICKET)
    for text in ("summarize-ticket", "support ticket", "support", "tickets.read"):
        assert text in document


def test_config_validation() -> None:
    with pytest.raises(ValidationError, match="candidate_pool_size"):
        RetrievalLoomDiscoveryConfig(candidate_pool_size=0)  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValidationError, match="either engine"):
        RetrievalLoomDiscoveryConfig(engine=RetrievalEngine(EngineSetup()), setup=EngineSetup())
    with pytest.raises(ValidationError, match="setup"):
        RetrievalLoomDiscoveryConfig(setup=object())  # pyrefly: ignore[bad-argument-type]


async def test_hybrid_discovery_ranks_filters_and_tolerates_typos() -> None:
    provider = RetrievalLoomDiscoveryProvider()
    assert provider.scope == DEFAULT_SCOPE
    assert provider.config == RetrievalLoomDiscoveryConfig()
    await provider.index(catalog(*CATALOG))
    assert await provider.discover(ask("explain invoice", top_k=1)) == [INVOICE]
    assert await provider.discover(ask("suport tickt")) == [TICKET]
    assert PENDING not in await provider.discover(ask("draft ticket", top_k=10))
    assert await provider.discover(ask("ticket", tag="billing")) == []
    assert await provider.discover(ask("ticket", capability="tickets.read")) == [TICKET]
    assert await provider.discover(ask("deploy", name="deploy-service", version="2.0.0")) == [
        DEPLOY
    ]
    assert await provider.discover(ask("nothing-relevant-zzz")) == []
    await provider.aclose()


async def test_empty_query_lists_active_filtered_skills() -> None:
    provider = RetrievalLoomDiscoveryProvider()
    await provider.index(catalog(*CATALOG))
    expected = sorted((TICKET, INVOICE, DEPLOY), key=lambda skill: skill.skill_id)
    assert await provider.discover(ask("  ", top_k=10)) == expected
    assert await provider.discover(ask("", top_k=1)) == expected[:1]
    assert await provider.discover(ask("", tag="billing")) == [INVOICE]
    await provider.aclose()


class CountingEngine(RetrievalEngine):
    def __init__(self) -> None:
        super().__init__(EngineSetup())
        self.ingested: list[list[str]] = []
        self.deleted: list[list[str]] = []
        self.ingestions: list[IngestionRequest] = []
        self.retrievals: list[RetrievalRequest] = []

    async def ingest(self, request: IngestionRequest) -> IngestReport:
        self.ingestions.append(request)
        self.ingested.append([document.id for document in request.documents])
        return await super().ingest(request)

    async def delete(self, request: DeleteRequest) -> DeleteReport:
        self.deleted.append(list(request.document_ids))
        return await super().delete(request)

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        self.retrievals.append(request)
        return await super().retrieve(request)


async def test_reindex_ingests_only_changes_and_deletes_removed_skills() -> None:
    engine = CountingEngine()
    provider = provider_with(engine=engine)
    await provider.index(catalog(*CATALOG))
    assert engine.ingested == [[TICKET.skill_id, INVOICE.skill_id, DEPLOY.skill_id]]
    await provider.index(catalog(*CATALOG))
    assert len(engine.ingested) == 1
    renamed = TICKET.model_copy(
        update={"metadata": TICKET.metadata.model_copy(update={"description": "Triage alerts."})}
    )
    await provider.index(catalog(renamed, DEPLOY))
    assert engine.ingested[-1] == [renamed.skill_id]
    assert engine.deleted == [[INVOICE.skill_id]]
    assert await provider.discover(ask("invoice")) == []
    assert await provider.discover(ask("triage alerts")) == [renamed]
    await provider.aclose()
    assert engine.state.value != "closed"
    await engine.close()


async def test_config_is_forwarded_to_every_engine_request() -> None:
    engine = CountingEngine()
    scope = Scope(tenant_id="acme", collection="skills")
    execution = RetrievalExecutionConfig(fuzzy=False)
    provider = provider_with(
        engine=engine,
        scope=scope,
        execution=execution,
        claims=("team:support",),
        principal="agent-1",
        ingest_batch_size=2,
        candidate_pool_size=3,
    )
    await provider.index(catalog(*CATALOG))
    assert [len(batch) for batch in engine.ingested] == [2, 1]
    assert {(item.scope, item.principal) for item in engine.ingestions} == {(scope, "agent-1")}
    assert await provider.discover(ask("invoice", top_k=1)) == [INVOICE]
    sent = engine.retrievals[0]
    assert (sent.scope, sent.claims, sent.principal, sent.top_k) == (
        scope,
        ("team:support",),
        "agent-1",
        3,
    )
    assert sent.execution == execution
    await engine.close()


async def test_results_are_checked_against_the_indexed_catalog() -> None:
    engine = RetrievalEngine(EngineSetup())
    scope = Scope(tenant_id="shared", collection="skills")
    provider = provider_with(engine=engine, scope=scope)
    await provider.index(catalog(TICKET))
    stale = DocumentInput(
        id=TICKET.skill_id,
        source=SourceDescriptor(uri="skill://stale"),
        metadata={"tags": ["billing"]},
        representations=[TextRepresentation(text="ticket billing")],
    )
    stranger = DocumentInput(
        id="stranger",
        source=SourceDescriptor(uri="kb://stranger"),
        representations=[TextRepresentation(text="ticket stranger")],
    )
    await engine.ingest(IngestionRequest(documents=(stale, stranger), scope=scope))
    assert await provider.discover(ask("ticket", tag="billing")) == []
    assert await provider.discover(ask("ticket")) == [TICKET]
    await engine.close()


async def test_semantic_search_uses_the_configured_embedding_model() -> None:
    provider = provider_with(
        setup=EngineSetup(components=Components(embedding=KeywordEmbeddingModel()))
    )
    await provider.index(catalog(*CATALOG))
    assert (await provider.discover(ask("invoice invoice", top_k=1))) == [INVOICE]
    await provider.aclose()
    assert provider.engine.state.value == "closed"


class FailingEngine(RetrievalEngine):
    def __init__(self, fail: str) -> None:
        super().__init__(EngineSetup())
        self.fail = fail

    async def initialize(self) -> None:
        if self.fail == "initialize":
            raise RuntimeError("down")
        await super().initialize()

    async def ingest(self, request: IngestionRequest) -> IngestReport:
        if self.fail == "ingest":
            raise RuntimeError("down")
        report = await super().ingest(request)
        if self.fail == "rejected":
            item = report.documents[0]
            rejected = item.model_copy(update={"outcome": type(item.outcome)("rejected")})
            return report.model_copy(update={"documents": (rejected, *report.documents[1:])})
        return report

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        if self.fail == "retrieve":
            raise RuntimeError("down")
        return await super().retrieve(request)


@pytest.mark.parametrize(
    ("fail", "message"),
    [
        ("initialize", "initialize"),
        ("ingest", "could not index"),
        ("rejected", "did not index every Skill"),
    ],
)
async def test_index_failures_raise_discovery_errors(fail: str, message: str) -> None:
    provider = provider_with(engine=FailingEngine(fail))
    with pytest.raises(SkillDiscoveryError, match=message):
        await provider.index(catalog(*CATALOG))


async def test_initialize_failure_also_surfaces_from_discover() -> None:
    provider = provider_with(engine=FailingEngine("initialize"))
    with pytest.raises(SkillDiscoveryError, match="initialize"):
        await provider.discover(ask("ticket"))


async def test_retrieval_failure_raises_discovery_error() -> None:
    provider = provider_with(engine=FailingEngine("retrieve"))
    await provider.index(catalog(*CATALOG))
    with pytest.raises(SkillDiscoveryError, match="retrieval failed"):
        await provider.discover(ask("ticket"))


async def test_manager_closes_only_its_own_provider() -> None:
    injected = RetrievalLoomDiscoveryProvider()
    async with SkillManager(SkillManagerSetup(discovery=injected)) as manager:
        await manager.register_skill(RegisterSkillRequest(skill=INVOICE))
        assert await manager.discover(ask("invoice")) == [INVOICE]
    assert injected.engine.state.value != "closed"
    await injected.aclose()


async def test_discovery_provider_default_aclose_is_a_no_op() -> None:
    class Static(DiscoveryProvider):
        async def index(self, request: IndexSkillsRequest) -> None:
            del request

        async def discover(self, request: DiscoverSkillsRequest) -> list[Skill]:
            del request
            return []

    await Static().aclose()


class GatedEngine(RetrievalEngine):
    def __init__(self) -> None:
        super().__init__(EngineSetup())
        self.initializations = 0
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def initialize(self) -> None:
        self.initializations += 1
        self.started.set()
        await self.gate.wait()
        await super().initialize()


async def test_concurrent_first_use_initializes_the_engine_once() -> None:
    engine = GatedEngine()
    provider = provider_with(engine=engine)
    first = asyncio.create_task(provider.index(catalog(*CATALOG)))
    await engine.started.wait()
    second = asyncio.create_task(provider.discover(ask("ticket")))
    await asyncio.sleep(0)
    engine.gate.set()
    await asyncio.gather(first, second)
    assert engine.initializations == 1
    assert await provider.discover(ask("ticket")) == [TICKET]
    await provider.aclose()
    await engine.close()


async def test_operations_after_aclose_are_rejected() -> None:
    engine = GatedEngine()
    provider = provider_with(engine=engine)
    initializing = asyncio.create_task(provider.discover(ask("ticket")))
    await engine.started.wait()
    closing = asyncio.create_task(provider.aclose())
    await asyncio.sleep(0)
    waiting = asyncio.create_task(provider.discover(ask("ticket")))
    await asyncio.sleep(0)
    engine.gate.set()
    assert await initializing == []
    await closing
    with pytest.raises(SkillDiscoveryError, match="closed"):
        await waiting
    with pytest.raises(SkillDiscoveryError, match="closed"):
        await provider.index(catalog(*CATALOG))
    with pytest.raises(SkillDiscoveryError, match="closed"):
        await provider.discover(ask(""))
    await provider.aclose()
    await engine.close()


def gate(
    monkeypatch: pytest.MonkeyPatch, target: object, name: str
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold calls of ``target.name`` until released; return ``(started, release)``."""
    started, release = asyncio.Event(), asyncio.Event()
    original = getattr(target, name)

    async def held(*args: Any) -> Any:
        started.set()
        await release.wait()
        return await original(*args)

    monkeypatch.setattr(target, name, held)
    return started, release


@pytest.mark.parametrize("operation", ["retrieve", "ingest"])
async def test_aclose_waits_for_running_operations_before_closing_the_engine(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    provider = RetrievalLoomDiscoveryProvider()
    if operation == "retrieve":
        await provider.index(catalog(*CATALOG))
    started, release = gate(monkeypatch, provider.engine, operation)
    running = asyncio.create_task(
        provider.discover(ask("ticket"))
        if operation == "retrieve"
        else provider.index(catalog(*CATALOG))
    )
    await started.wait()
    closing = asyncio.create_task(provider.aclose())
    await asyncio.sleep(0.01)
    assert not closing.done()
    assert provider.engine.state.value != "closed"
    release.set()
    result = await running
    await closing
    assert result == ([TICKET] if operation == "retrieve" else None)
    assert provider.engine.state.value == "closed"


async def test_a_cancelled_discovery_does_not_block_aclose(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = RetrievalLoomDiscoveryProvider()
    await provider.index(catalog(*CATALOG))
    started, _ = gate(monkeypatch, provider.engine, "retrieve")
    running = asyncio.create_task(provider.discover(ask("ticket")))
    await started.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.wait_for(provider.aclose(), timeout=5)
    assert provider.engine.state.value == "closed"


async def test_an_engine_close_failure_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = RetrievalLoomDiscoveryProvider()
    real_close = provider.engine.close
    attempts = 0

    async def flaky() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("postgresql://admin:hunter2@vectors")
        await real_close()

    monkeypatch.setattr(provider.engine, "close", flaky)
    with pytest.raises(SkillDiscoveryError, match="failed to close: RuntimeError") as caught:
        await provider.aclose()
    assert "hunter2" not in str(caught.value)
    # The provider stays closed to new work while its engine is still open.
    with pytest.raises(SkillDiscoveryError, match="closed"):
        await provider.discover(ask("ticket"))
    await provider.aclose()
    await provider.aclose()
    assert attempts == 2


async def test_concurrent_aclose_calls_share_one_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = RetrievalLoomDiscoveryProvider()
    real_close = provider.engine.close
    release = asyncio.Event()
    calls = 0

    async def slow() -> None:
        nonlocal calls
        calls += 1
        await release.wait()
        await real_close()

    monkeypatch.setattr(provider.engine, "close", slow)
    closers = [asyncio.create_task(provider.aclose()) for _ in range(3)]
    await asyncio.sleep(0)
    assert not any(closer.done() for closer in closers)
    release.set()
    await asyncio.gather(*closers)
    assert calls == 1


async def test_a_cancelled_aclose_still_finishes_closing_the_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = RetrievalLoomDiscoveryProvider()
    real_close = provider.engine.close
    entered, release = asyncio.Event(), asyncio.Event()
    closed = False

    async def slow() -> None:
        nonlocal closed
        entered.set()
        await release.wait()
        await real_close()
        closed = True

    monkeypatch.setattr(provider.engine, "close", slow)
    closer = asyncio.create_task(provider.aclose())
    await entered.wait()
    closer.cancel()
    await asyncio.sleep(0)
    # The cancelled caller waits for the cleanup it started instead of abandoning it.
    assert not closer.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await closer
    assert closed
    await provider.aclose()
