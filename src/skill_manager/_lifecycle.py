"""Open/closing/closed lifecycle shared by the manager and the discovery provider."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable


class LifecycleState(StrEnum):
    """The state of a closable resource.

    ``OPEN`` accepts operations. ``CLOSING`` waits for running operations,
    then releases owned resources. ``CLOSED`` released everything. ``FAILED``
    could not release everything; calling ``aclose`` again retries what is
    left. Only ``OPEN`` accepts new operations.
    """

    OPEN = "open"
    CLOSING = "closing"
    CLOSED = "closed"
    FAILED = "failed"


class Lifecycle:
    """Track running operations and run cleanup once per ``aclose`` attempt.

    Concurrent ``close`` callers share one cleanup attempt, and its outcome
    is delivered to all of them. A failed attempt is retried only by a
    ``close`` call made after at least one caller has received the failure,
    so a fast failure is never retried behind a concurrent caller's back.

    Cancelling a caller while running operations are still awaited releases
    that caller at once if others are waiting; if it was the last caller, the
    attempt is abandoned: nothing was released, the state becomes ``FAILED``
    and a later ``close`` retries. Once cleanup has started it is never
    cancelled by a caller: a cancelled caller waits for it to end, then
    receives the cancellation, so resources are never left half-closed.

    Args:
        closed_error: Builds the error raised by operations started after closing began.
    """

    def __init__(self, closed_error: Callable[[], Exception]) -> None:
        self._closed_error = closed_error
        self._state = LifecycleState.OPEN
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._cleanup: asyncio.Task[None] | None = None
        self._observed = False
        self._waiters = 0
        self._releasing = False

    @property
    def state(self) -> LifecycleState:
        """Return the current lifecycle state."""
        return self._state

    @asynccontextmanager
    async def operation(self) -> AsyncGenerator[None]:
        """Track one operation; raise the closed error once closing has begun."""
        if self._state is not LifecycleState.OPEN:
            raise self._closed_error()
        self._active += 1
        self._idle.clear()
        try:
            yield
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

    async def close(self, cleanup: Callable[[], Awaitable[None]]) -> None:
        """Stop new operations, wait for running ones, then run ``cleanup``.

        A closed lifecycle returns at once. After a failed cleanup, the next
        call runs ``cleanup`` again; it must therefore skip what it already
        released.

        Raises:
            Exception: Whatever ``cleanup`` raised; the state becomes ``FAILED``.
            asyncio.CancelledError: If the caller was cancelled; once cleanup
                has started, delivered only after it has finished.
        """
        if self._state is LifecycleState.CLOSED:
            return
        task = self._cleanup
        if task is None or (task.done() and self._observed):
            self._state = LifecycleState.CLOSING
            self._observed = False
            task = self._cleanup = asyncio.ensure_future(self._run(cleanup))
        if await self._wait(task):
            if task.done():
                self._observed = True
                if not task.cancelled():
                    task.exception()  # Retrieved here; the caller receives its cancellation.
            raise asyncio.CancelledError
        self._observed = True
        task.result()

    async def _wait(self, task: asyncio.Task[None]) -> bool:
        """Wait for ``task``; return whether this caller was cancelled."""
        cancelled = False
        self._waiters += 1
        try:
            while not task.done():
                try:
                    await asyncio.wait((task,))
                except asyncio.CancelledError:
                    cancelled = True
                    if self._releasing:
                        continue
                    if self._waiters > 1:
                        break
                    task.cancel()
        finally:
            self._waiters -= 1
        return cancelled

    async def _run(self, cleanup: Callable[[], Awaitable[None]]) -> None:
        try:
            await self._idle.wait()
            self._releasing = True
            await cleanup()
        except BaseException:
            self._state = LifecycleState.FAILED
            raise
        finally:
            self._releasing = False
        self._state = LifecycleState.CLOSED


__all__ = ["Lifecycle", "LifecycleState"]
