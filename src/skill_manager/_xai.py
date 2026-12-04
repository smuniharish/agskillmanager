"""Mandatory AGXAI evidence for governed Skill operations."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from agxai import (
    DecisionInput,
    DecisionType,
    EvidenceInput,
    EvidenceType,
    FailureMode,
    XAIConfig,
    XAIRuntime,
)

from skill_manager._async import run_to_completion
from skill_manager.errors import SkillEvidenceError
from skill_manager.observability import InMemorySkillEvidence

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

    from agxai import Run

logger = logging.getLogger(__name__)
APPLICATION_ID = "agskillmanager"
# Evidence metadata values; never free text written by a user or a model.
type EvidenceValue = str | int | bool


def default_runtime() -> XAIRuntime:
    """Return the runtime used when none is configured: strict, evidence kept in memory."""
    logger.info("skill_evidence_in_memory")
    return XAIRuntime(
        XAIConfig(failure_mode=FailureMode.STRICT),
        application_id=APPLICATION_ID,
        plugins=(InMemorySkillEvidence(),),
    )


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


class Recorder:
    """Records the evidence and decision of one governed operation into its run."""

    def __init__(self, runtime: XAIRuntime, run: Run, operation: str) -> None:
        self._runtime = runtime
        self._run = run
        self._operation = operation

    async def record(
        self,
        *,
        evidence_type: EvidenceType,
        decision_type: DecisionType,
        summary: str,
        metadata: Mapping[str, EvidenceValue],
    ) -> None:
        """Record one evidence item and the decision linked to it.

        Raises:
            SkillEvidenceError: If either cannot be recorded.
        """
        details = {"operation": self._operation, **metadata}
        try:
            evidence = await self._runtime.record_evidence(
                EvidenceInput(evidence_type=evidence_type, summary=summary, metadata=details),
                run=self._run,
            )
            await self._runtime.record_decision(
                DecisionInput(
                    selected_action=self._operation,
                    decision_type=decision_type,
                    evidence_ids=(evidence.id,),
                    metadata=details,
                ),
                run=self._run,
            )
        except Exception as error:
            raise SkillEvidenceError(
                f"AGXAI evidence of {self._operation} could not be recorded"
            ) from error


@asynccontextmanager
async def evidence_run(
    runtime: XAIRuntime, operation: str, context: Mapping[str, str]
) -> AsyncGenerator[Recorder]:
    """Scope one governed operation to an AGXAI run.

    The run active in the caller's context is joined and left open for its
    owner. Otherwise a run is started, made current, and finished with the
    operation's outcome: a failed or cancelled operation finishes a failed
    or cancelled run.

    Args:
        runtime: The manager's runtime.
        operation: The operation name, recorded as the selected action.
        context: Correlation metadata, such as tenant and thread IDs.

    Raises:
        SkillEvidenceError: If the run cannot be started, or cannot be
            finished after a successful operation. When the operation itself
            failed, a finishing failure is logged and noted on its error.
    """
    current = runtime.current_run
    if current is not None:
        yield Recorder(runtime, current, operation)
        return
    try:
        run = await runtime.start_run(
            {"metadata": {"component": APPLICATION_ID, "operation": operation, **context}}
        )
    except Exception as error:
        raise SkillEvidenceError(
            f"the AGXAI evidence run of {operation} could not start"
        ) from error
    outcome: BaseException | None = None
    try:
        with runtime.activate_run(run):
            yield Recorder(runtime, run, operation)
    except BaseException as error:
        outcome = error
        raise
    finally:
        await _finish(runtime, run, operation, outcome)


async def _finish(
    runtime: XAIRuntime, run: Run, operation: str, outcome: BaseException | None
) -> None:
    cancelled = isinstance(outcome, asyncio.CancelledError)
    try:
        await run_to_completion(
            runtime.finish_run(run, None if cancelled else outcome, cancelled=cancelled)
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


__all__ = ["Recorder", "check_runtime", "default_runtime", "evidence_run"]
