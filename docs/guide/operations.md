# Refresh and operations

`await manager.refresh()` reloads sources, rebuilds discovery and invalidates
capability caches. With a `RefreshEngine`, it first passes the given refresh-engine
`RefreshRequest` (an incremental manual refresh by default) to that engine, so
`mode`, `resource_ids`, `selector`, `trigger`, `metadata` and `correlation_id`
are all available:

```python
from refresh_engine import RefreshMode, RefreshRequest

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

Keyed locks serialize in-process writes. Shared PostgreSQL registries add database
enforcement across processes. Writes across source, registry and feedback systems
use compensation, not atomic cross-system transactions. Provision backups and
reconcile operational failures.

Logs use Python logging. Lifecycle events exclude raw instruction and query
contents. Sink or XAI failures are logged and retained in bounded
`observability_errors` without hiding the business result.
