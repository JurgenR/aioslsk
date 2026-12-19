import asyncio

import pytest

from aioslsk._util.tasks import Once
from tests.waiting import let_the_loop_run


class Operation:
    def __init__(self) -> None:
        self.runs = 0
        self.release = asyncio.Event()
        self.error: Exception | None = None

    async def __call__(self) -> None:
        self.runs += 1
        await self.release.wait()
        if self.error is not None:
            raise self.error


async def test_callers_share_one_run():
    operation = Operation()
    once = Once(operation, name='test')
    callers = [asyncio.ensure_future(once.run()) for _ in range(3)]
    await let_the_loop_run()
    assert once.started and not once.done

    operation.release.set()
    await asyncio.gather(*callers)

    assert operation.runs == 1
    assert once.done


async def test_a_later_caller_does_not_start_over():
    operation = Operation()
    operation.release.set()
    once = Once(operation, name='test')

    await once.run()
    await once.run()

    assert operation.runs == 1


async def test_a_cancelled_caller_leaves_the_run_going():
    operation = Operation()
    once = Once(operation, name='test')
    first = asyncio.ensure_future(once.run())
    await let_the_loop_run()

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.ensure_future(once.run())
    await let_the_loop_run()
    assert not second.done()

    operation.release.set()
    await second

    assert operation.runs == 1


async def test_the_failure_is_raised_for_every_caller():
    operation = Operation()
    operation.error = RuntimeError("boom")
    once = Once(operation, name='test')
    first = asyncio.ensure_future(once.run())
    await let_the_loop_run()
    operation.release.set()

    with pytest.raises(RuntimeError):
        await first
    with pytest.raises(RuntimeError):
        await once.run()


async def test_a_failure_nobody_waits_for_is_not_reported_as_unretrieved():
    operation = Operation()
    operation.error = RuntimeError("boom")
    once = Once(operation, name='test')
    caller = asyncio.ensure_future(once.run())
    await let_the_loop_run()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    operation.release.set()
    await let_the_loop_run()

    assert once.done  # and the leak checks see no unretrieved exception
