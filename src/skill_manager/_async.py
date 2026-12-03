"""Cancellation-safe execution of multi-step mutations."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Coroutine
    from typing import Any


async def run_to_completion[T](operation: Coroutine[Any, Any, T]) -> T:
    """Run ``operation`` to the end, then deliver any cancellation received meanwhile.

    A mutation that writes to several stores must either commit everywhere or
    roll back; cancelling it between two writes would leave them inconsistent.
    The operation runs in its own task, so cancelling the caller only takes
    effect once the operation has committed or compensated.

    Raises:
        asyncio.CancelledError: After completion, when the caller was cancelled;
            a failure of the operation is chained as its cause.
    """
    task = asyncio.ensure_future(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        error = None if task.cancelled() else task.exception()
        raise asyncio.CancelledError from error
    return task.result()


__all__ = ["run_to_completion"]
