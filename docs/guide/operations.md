# Refresh and operations

`await manager.refresh(RefreshRequest())` reloads sources, rebuilds discovery and
invalidates capability caches; the refresh-engine `RefreshRequest` argument is
required. With a `RefreshEngine`, the manager first passes that request to the
engine, so `mode`, `resource_ids`, `selector`, `trigger`, `metadata` and
`correlation_id` are all available:

```python
from refresh_engine import RefreshMode, RefreshRequest

await manager.refresh(RefreshRequest())
await manager.refresh(RefreshRequest(mode=RefreshMode.FULL, metadata={"reason": "deploy"}))
```

Healthy sources are committed even if another fails. Failure raises
`SkillSourceError`; inspect `source_errors` for details. Do not treat a partially
healthy catalog as complete without checking errors.

`await manager.schedule_refresh(ScheduleRefreshRequest(interval=..., run_immediately=False, events=None, mode=..., metadata={...}))`
starts an `AsyncScheduler` that sends a `SCHEDULED` `RefreshRequest` with the given
`mode` and `metadata`; `manager.aclose()` stops it. A second scheduler
raises `SkillGovernanceError`. For external scheduling, schedule the public
`manager.refresh` coroutine yourself, retaining all scheduler-specific options.

## Failures and compensation

Writes across source, registry and feedback systems use compensation, not atomic
cross-system transactions (see the [write flow](storage.md#write-and-compensation-flow)
and the [approval flow](governance.md#approval-flow)). When a step fails, the
manager undoes the earlier steps and re-raises the original error. If an undo step
also fails, it raises `SkillRollbackError`, an `ExceptionGroup` whose
`exceptions[0]` is the original error and whose remaining exceptions are the
compensation failures:

```python
from skill_manager import RegisterSkillRequest, SkillRollbackError


async def register(manager, skill):
    try:
        return await manager.register_skill(RegisterSkillRequest(skill=skill))
    except SkillRollbackError as error:
        original = error.exceptions[0]
        ...  # alert; stores may disagree until refresh(RefreshRequest())
        raise
```

## Cancellation

Mutations (register, generate, approve, reject, remove and the commit of each
source during a refresh) are serialized by one mutation lock and run in their own
task. Cancelling the caller does not stop a
mutation half-way: it runs to completion (committing or compensating), and then
`asyncio.CancelledError` is re-raised to the caller, with any failure of the
operation chained as its cause. A cancelled call may therefore still have taken
effect; read the catalog to find out.

## Closing

`aclose()` marks the manager as closing, stops the scheduler, waits for in-flight
operations and closes the defaults it created. Cleanup failures are raised together
as an `ExceptionGroup`; a second `aclose()` is a no-op. Operations started after
closing raise `SkillManagerClosedError`.

## Multiple processes

Keyed locks serialize in-process writes. Registries use compare-and-swap, and a
shared PostgreSQL registry enforces one active revision per name/version across
processes. Sources are written before the registry and have no compare-and-swap,
so concurrent cross-process writes of the same `skill_id` can make a source
diverge from the registry until the next refresh. Provision backups and reconcile
operational failures.

Logs use Python logging. Lifecycle events exclude raw instruction and query
contents. Sink or XAI failures are logged and retained in bounded
`observability_errors` (`"event.name: ErrorType"` strings) without hiding the
business result.
