"""The shared open/closing/closed lifecycle of the manager and the discovery provider."""

from __future__ import annotations

import asyncio

import pytest
from agxai import StartRunRequest

from skill_manager import SkillManager, SkillManagerClosedError, SkillQuery
from skill_manager._lifecycle import Lifecycle, LifecycleState


class ClosedError(Exception):
    pass


def lifecycle() -> Lifecycle:
    return Lifecycle(ClosedError)


async def test_close_waits_for_running_operations_and_rejects_new_ones() -> None:
    life, order = lifecycle(), []
    entered, release = asyncio.Event(), asyncio.Event()

    async def work() -> None:
        async with life.operation():
            entered.set()
            await release.wait()
            order.append("operation")

    async def cleanup() -> None:
        order.append("cleanup")

    worker = asyncio.create_task(work())
    await entered.wait()
    closer = asyncio.create_task(life.close(cleanup))
    await asyncio.sleep(0)
    assert life.state is LifecycleState.CLOSING
    with pytest.raises(ClosedError):
        async with life.operation():
            pass
    release.set()
    await asyncio.gather(worker, closer)
    assert (life.state, order) == (LifecycleState.CLOSED, ["operation", "cleanup"])
    await life.close(cleanup)
    assert order == ["operation", "cleanup"]


async def test_a_failed_cleanup_is_retried_and_stays_closed_to_new_work() -> None:
    life, attempts = lifecycle(), []

    async def cleanup() -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("engine")

    with pytest.raises(RuntimeError, match="engine"):
        await life.close(cleanup)
    assert life.state is LifecycleState.FAILED
    with pytest.raises(ClosedError):
        async with life.operation():
            pass
    await life.close(cleanup)
    assert (life.state, len(attempts)) == (LifecycleState.CLOSED, 2)


async def test_cancelling_a_close_that_still_waits_abandons_it() -> None:
    life, entered = lifecycle(), asyncio.Event()
    released = []

    async def stuck() -> None:
        async with life.operation():
            entered.set()
            await asyncio.Event().wait()

    async def cleanup() -> None:
        released.append(True)

    worker = asyncio.create_task(stuck())
    await entered.wait()
    closer = asyncio.create_task(life.close(cleanup))
    await asyncio.sleep(0)
    closer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closer
    # Nothing was released; the lifecycle stays closed to new work and can be closed later.
    assert (life.state, released) == (LifecycleState.FAILED, [])
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    await life.close(cleanup)
    assert (life.state, released) == (LifecycleState.CLOSED, [True])


async def test_cancelling_a_close_during_cleanup_waits_for_it_and_keeps_its_failure() -> None:
    life = lifecycle()
    entered, release = asyncio.Event(), asyncio.Event()

    async def cleanup() -> None:
        entered.set()
        await release.wait()
        raise RuntimeError("engine")

    closers = [asyncio.create_task(life.close(cleanup)) for _ in range(2)]
    await entered.wait()
    closers[0].cancel()
    await asyncio.sleep(0)
    assert not closers[0].done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await closers[0]
    with pytest.raises(RuntimeError, match="engine"):
        await closers[1]
    assert life.state is LifecycleState.FAILED


async def test_a_fast_failure_is_shared_with_a_caller_that_arrives_before_it_is_seen() -> None:
    life, attempts, failed = lifecycle(), [], asyncio.Event()

    async def cleanup() -> None:
        attempts.append(1)
        failed.set()
        raise RuntimeError("engine")

    first = asyncio.create_task(life.close(cleanup))
    await failed.wait()
    # The attempt has failed, but no caller has received the failure yet.
    second = asyncio.create_task(life.close(cleanup))
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert [str(result) for result in results] == ["engine", "engine"]
    assert len(attempts) == 1
    # Once the failure was delivered, the next call retries.
    with pytest.raises(RuntimeError):
        await life.close(cleanup)
    assert len(attempts) == 2


async def test_concurrent_closes_share_a_slow_failure() -> None:
    life, attempts, release = lifecycle(), [], asyncio.Event()

    async def cleanup() -> None:
        attempts.append(1)
        await release.wait()
        raise RuntimeError("engine")

    closers = [asyncio.create_task(life.close(cleanup)) for _ in range(3)]
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*closers, return_exceptions=True)
    assert [str(result) for result in results] == ["engine"] * 3
    assert len(attempts) == 1


async def test_a_cancelled_caller_does_not_abandon_the_close_of_others() -> None:
    life, entered, finish = lifecycle(), asyncio.Event(), asyncio.Event()
    released = []

    async def work() -> None:
        async with life.operation():
            entered.set()
            await finish.wait()

    async def cleanup() -> None:
        released.append(True)

    worker = asyncio.create_task(work())
    await entered.wait()
    closers = [asyncio.create_task(life.close(cleanup)) for _ in range(3)]
    await asyncio.sleep(0)
    closers[0].cancel()
    closers[1].cancel()
    for closer in closers[:2]:
        with pytest.raises(asyncio.CancelledError):
            await closer
    assert life.state is LifecycleState.CLOSING
    finish.set()
    await asyncio.gather(worker, closers[2])
    assert (life.state, released) == (LifecycleState.CLOSED, [True])


async def test_cancelling_every_caller_abandons_the_close() -> None:
    life, entered = lifecycle(), asyncio.Event()

    async def work() -> None:
        async with life.operation():
            entered.set()
            await asyncio.Event().wait()

    async def cleanup() -> None:
        raise AssertionError

    worker = asyncio.create_task(work())
    await entered.wait()
    closers = [asyncio.create_task(life.close(cleanup)) for _ in range(2)]
    await asyncio.sleep(0)
    for closer in closers:
        closer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closer
    assert life.state is LifecycleState.FAILED
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker


async def test_concurrent_manager_closes_share_one_shutdown() -> None:
    manager = SkillManager()
    await manager.list_skills(SkillQuery())
    await asyncio.gather(*(manager.aclose() for _ in range(3)))
    with pytest.raises(SkillManagerClosedError):
        await manager.list_skills(SkillQuery())


async def test_a_cancelled_manager_close_still_releases_its_resources() -> None:
    manager = SkillManager()
    runtime = manager.xai_runtime
    closer = asyncio.create_task(manager.aclose())
    await asyncio.sleep(0)
    closer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closer
    await manager.aclose()
    with pytest.raises(Exception, match="closed"):
        await runtime.start_run(StartRunRequest())
