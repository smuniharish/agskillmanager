"""Mandatory AGXAI evidence for governed Skill operations.

Each governed operation records one evidence item and one decision linked to
it. AGXAI offers no transaction spanning the two writes and no idempotency
key, so the pair is not atomic. Instead:

* The pair is identified by an ``operation_key``: a digest of the
  operation, the evidence and decision types, the summary and the metadata.
  Both artifacts carry it in their metadata, so an auditor can correlate an
  evidence item with its decision, and attempts of one operation with each
  other, across runs.
* An `EvidenceLedger` remembers, per run, the pairs already recorded and the
  evidence still waiting for its decision. Recording the same pair again in
  the same run (a retry inside a caller-owned run) records nothing if the
  decision exists, and only the decision if the evidence exists.
* The pair is recorded under the ledger's lock, so concurrent attempts in
  one run never record it twice. Cancellation is not shielded, so a hung
  plugin cannot block it; a cancelled attempt leaves the evidence pending and
  a retry in the same run records only the missing decision.
* A failed or cancelled attempt in a run the manager started finishes that
  run as failed or cancelled; its evidence remains, marked by the run's
  outcome. A run the caller owns is joined and never finished here.

If a plugin persists an artifact and then raises, AGXAI reports a failure
and a retry may record that artifact again; durable plugins that need
exactly-once storage can deduplicate by ``operation_key``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from agxai import (
    DecisionInput,
    DecisionType,
    EvidenceInput,
    EvidenceType,
    ExecutionContext,
    FailureMode,
    FinishRunRequest,
    StartRunRequest,
    XAIConfig,
    XAIRuntime,
)

from skill_manager._async import run_to_completion
from skill_manager._redaction import public_error
from skill_manager.errors import SkillEvidenceError
from skill_manager.observability import InMemorySkillEvidence

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping
    from uuid import UUID

    from agxai import Run
    from feedback_manager import ExecutionContext as FeedbackExecutionContext

logger = logging.getLogger(__name__)
APPLICATION_ID = "agskillmanager"
# Evidence metadata values; never free text written by a user or a model.
type EvidenceValue = str | int | bool


def default_runtime() -> XAIRuntime:
    """Return the runtime used when none is configured: strict, evidence kept in memory."""
    logger.info("skill_evidence_in_memory")
    runtime = XAIRuntime(XAIConfig(application_id=APPLICATION_ID, failure_mode=FailureMode.STRICT))
    runtime.plugins.add(InMemorySkillEvidence())
    return runtime


def check_runtime(runtime: XAIRuntime) -> None:
    """Raise if ``runtime`` could lose evidence without failing the operation.

    Raises:
        ValueError: If it ignores failures or has no plugin to receive evidence.
    """
    if runtime.config.failure_mode is FailureMode.FAIL_OPEN:
        raise ValueError(
            "xai_runtime must use FailureMode.FAIL_CLOSED or FailureMode.STRICT,"
            " so a failure to record evidence is never ignored"
        )
    if not runtime.plugins.plugins:
        raise ValueError("xai_runtime needs at least one XAIPlugin to receive evidence")


@dataclass(slots=True)
class _RunLedger:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Evidence ID of each pair whose decision is not recorded yet.
    pending: dict[str, UUID] = field(default_factory=dict)
    decided: set[str] = field(default_factory=set)


class EvidenceLedger:
    """The evidence/decision pairs recorded in each AGXAI run, forgotten with the run."""

    def __init__(self) -> None:
        self._runs: WeakKeyDictionary[Run, _RunLedger] = WeakKeyDictionary()

    def of(self, run: Run) -> _RunLedger:
        ledger = self._runs.get(run)
        if ledger is None:
            ledger = self._runs[run] = _RunLedger()
        return ledger


def operation_key(
    evidence_type: EvidenceType,
    decision_type: DecisionType,
    summary: str,
    details: Mapping[str, EvidenceValue],
) -> str:
    """Return the stable identity of one evidence/decision pair."""
    payload = json.dumps(
        [evidence_type.value, decision_type.value, summary, sorted(details.items())],
        separators=(",", ":"),
    )
    return sha256(payload.encode()).hexdigest()[:32]


class Recorder:
    """Records the evidence and decision of one governed operation into its run."""

    def __init__(
        self, runtime: XAIRuntime, run: Run, operation: str, ledger: EvidenceLedger
    ) -> None:
        self._runtime = runtime
        self._run = run
        self._operation = operation
        self._ledger = ledger

    async def record(
        self,
        *,
        evidence_type: EvidenceType,
        decision_type: DecisionType,
        summary: str,
        metadata: Mapping[str, EvidenceValue],
    ) -> None:
        """Record one evidence item and the decision linked to it, once per run.

        Raises:
            SkillEvidenceError: If either cannot be recorded; a retry in the
                same run resumes where this attempt stopped.
        """
        details: dict[str, EvidenceValue] = {"operation": self._operation, **metadata}
        details["operation_key"] = operation_key(evidence_type, decision_type, summary, details)
        try:
            await self._record(evidence_type, decision_type, summary, details)
        except Exception as error:
            raise SkillEvidenceError(
                f"AGXAI evidence of {self._operation} could not be recorded"
            ) from error

    async def _record(
        self,
        evidence_type: EvidenceType,
        decision_type: DecisionType,
        summary: str,
        details: dict[str, EvidenceValue],
    ) -> None:
        key = str(details["operation_key"])
        ledger = self._ledger.of(self._run)
        async with ledger.lock:
            if key in ledger.decided:
                return
            evidence_id = ledger.pending.get(key)
            if evidence_id is None:
                evidence = await self._runtime.record_evidence(
                    EvidenceInput(evidence_type=evidence_type, summary=summary, metadata=details)
                )
                evidence_id = ledger.pending[key] = evidence.id
            await self._runtime.record_decision(
                DecisionInput(
                    selected_action=self._operation,
                    decision_type=decision_type,
                    evidence_ids=(evidence_id,),
                    metadata=details,
                )
            )
            del ledger.pending[key]
            ledger.decided.add(key)


@asynccontextmanager
async def evidence_run(
    runtime: XAIRuntime,
    operation: str,
    context: FeedbackExecutionContext | None,
    ledger: EvidenceLedger,
) -> AsyncGenerator[Recorder]:
    """Scope one governed operation to an AGXAI run.

    The run active in the caller's context is joined and left open for its
    owner. Otherwise a run is started, made current, and finished with the
    operation's outcome: a failed or cancelled operation finishes a failed
    or cancelled run.

    Args:
        runtime: The manager's runtime.
        operation: The operation name, recorded as the selected action.
        context: The feedback context used to correlate the run with the calling agent.
        ledger: The pairs already recorded per run, owned by the manager.

    Raises:
        SkillEvidenceError: If the run cannot be started, or cannot be
            finished after a successful operation. When the operation itself
            failed, a finishing failure is logged and noted on its error.
    """
    current = runtime.current_run
    if current is not None:
        yield Recorder(runtime, current, operation, ledger)
        return
    metadata = {"component": APPLICATION_ID, "operation": operation}
    tenant_id = runtime.config.tenant_id
    if context is not None:
        if context.tenant_id is not None:
            tenant_id = context.tenant_id
        if context.thread_id is not None:
            metadata["agent_thread_id"] = context.thread_id
        if context.run_id is not None:
            metadata["agent_run_id"] = context.run_id
    try:
        run = await runtime.start_run(
            StartRunRequest(
                context=ExecutionContext(
                    application_id=runtime.config.application_id,
                    tenant_id=tenant_id,
                    graph_id=runtime.config.graph_id,
                    metadata=metadata,
                )
            )
        )
    except Exception as error:
        raise SkillEvidenceError(
            f"the AGXAI evidence run of {operation} could not start"
        ) from error
    outcome: BaseException | None = None
    try:
        with runtime.activate_run(run):
            yield Recorder(runtime, run, operation, ledger)
    except BaseException as error:
        outcome = error
        raise
    finally:
        await _finish(runtime, run, operation, outcome)


async def _finish(
    runtime: XAIRuntime, run: Run, operation: str, outcome: BaseException | None
) -> None:
    cancelled = isinstance(outcome, asyncio.CancelledError)
    # AGXAI records the error's message as evidence; it must never be a foreign message.
    error = None if cancelled or outcome is None else public_error(outcome)
    try:
        await run_to_completion(
            runtime.finish_run(FinishRunRequest(run=run, error=error, cancelled=cancelled))
        )
    except Exception as error:
        logger.warning(
            "skill_evidence_run_unfinished",
            extra={"operation": operation, "error_type": type(error).__name__},
        )
        if outcome is None:
            raise SkillEvidenceError(
                f"{operation} was applied, but its AGXAI evidence run could not be finished"
            ) from error
        outcome.add_note(f"its AGXAI evidence run could not be finished: {type(error).__name__}")


__all__ = [
    "EvidenceLedger",
    "Recorder",
    "check_runtime",
    "default_runtime",
    "evidence_run",
    "operation_key",
]
