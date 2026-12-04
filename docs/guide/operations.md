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

One mutation lock serializes a manager's own writes; it is process-local. Across
managers and processes, source writes are conditional on the expected document
under the source's lock (a directory file lock or a PostgreSQL advisory lock), and
registry writes are compare-and-swap, so a stale manager raises
`SkillConflictError` instead of overwriting newer work. Call
`refresh(RefreshRequest())` and retry. See
[concurrency across processes](storage.md#concurrency-across-processes).

## Error messages

Errors raised to callers are sanitized at the manager boundary. Messages written
by this package are kept. Errors raised by injected components (sources,
registries, providers, feedback stores) and third-party libraries may carry
DSNs, tokens or other secrets, so they are replaced by an error of the same
category (`SkillSourceError`, `SkillDiscoveryError`, ..., or `SkillManagerError`)
whose message names only the original type. The original is chained as
`__cause__` for secure, internal diagnostics; never log it where untrusted users
can read it. `source_errors`, `observability_errors` and events hold type names
only.

Logs use Python logging and carry IDs and error types, never error messages. Lifecycle events exclude raw instruction and query
contents. Sink or XAI failures are logged and retained in bounded
`observability_errors` (`"event.name: ErrorType"` strings) without hiding the
business result.
