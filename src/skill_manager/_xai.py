"""Record Skill governance decisions into an agxai `XAIRuntime`."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agxai import DecisionInput, EvidenceInput, XAIRuntime


async def record_decision(
    runtime: XAIRuntime, evidence: EvidenceInput, decision: DecisionInput
) -> None:
    """Record one evidence item and the decision it supports.

    The decision is linked to the recorded evidence. The records join the run
    active in the current context; without one, a dedicated run wraps them so
    every decision is still explained.
    """
    run = runtime.current_run
    owned = run is None
    if run is None:
        run = await runtime.start_run(
            {"component": "agskillmanager", "operation": decision.selected_action}
        )
    error: BaseException | None = None
    try:
        recorded = await runtime.record_evidence(evidence, run=run)
        linked = decision.model_copy(update={"evidence_ids": (*decision.evidence_ids, recorded.id)})
        await runtime.record_decision(linked, run=run)
    except BaseException as caught:
        error = caught
        raise
    finally:
        if owned:
            await runtime.finish_run(run, error)
