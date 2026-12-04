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
operation chained (sanitized) as its cause. A cancelled call may therefore still have taken
effect; read the catalog to find out.

## Closing

The manager and `RetrievalLoomDiscoveryProvider` share one lifecycle:

```mermaid
stateDiagram-v2
    [*] --> OPEN
    OPEN --> CLOSING: aclose()
    CLOSING --> CLOSED: every owned resource released
    CLOSING --> FAILED: a release failed, or aclose() was cancelled before releasing
    FAILED --> CLOSING: aclose() again
    CLOSED --> CLOSED: aclose() is a no-op
```

- Once closing begins, new operations raise `SkillManagerClosedError`
  (`SkillDiscoveryError` for the provider); this never reverts, even after a
  failed close.
- `aclose()` waits for in-flight operations, then releases owned resources.
  Concurrent `aclose()` calls share one shutdown and see the same outcome, even
  when it fails at once: a failed attempt is retried only by an `aclose()` made
  after a caller has received the failure.
- A cancelled caller that is still waiting for operations leaves at once; the
  shutdown goes on for the other callers. If it was the last caller, nothing has
  been released: the lifecycle becomes `FAILED` and a later `aclose()` finishes
  it. Once releasing has started, no caller can cancel it: it runs to completion
  and the cancellation is re-raised afterwards, so owned resources are never
  left half-closed.
- Every owned resource is attempted even when another fails, is cancelled, or
  the shutdown task itself is cancelled (for example by the event loop shutting
  down, in which case the cancellation is re-raised once all were attempted).
- Release failures are sanitized and raised together as an `ExceptionGroup`. A
  later `aclose()` retries only the resources that failed; released ones are
  never closed twice. Injected resources are never closed.
- `aclose()` stops the refresh scheduler first; a scheduled refresh that fires
  while closing is refused.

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
whose message names only the original type. The `__cause__`/`__context__`
chain and exception-group members are sanitized the same way, so the raised
error and its formatted traceback carry the category, operation and type names
but no foreign message. To diagnose an injected component, log inside it, where
its own secrets are under its control. `source_errors`, `observability_errors`
and events hold type names only.

`source_errors` is keyed `"source_id:locator"`. Locators and reasons of the
package's own sources are kept. For custom sources, which may put DSNs or
credential-bearing URLs in their locators and error text, the locator is replaced
by `document-<12 hex chars of its SHA-256>` and the reason by
`"the reason reported by a custom source is withheld"`; the manager's own reasons
(malformed document, duplicate Skill ID, invalid snapshot) are kept. A source that
fails entirely is reported under its `source_id` with the error type only.

Logs use Python logging and carry IDs and error types, never error messages. Lifecycle events exclude raw instruction and query
contents. Sink or XAI failures are logged and retained in bounded
`observability_errors` (`"event.name: ErrorType"` strings) without hiding the
business result.
