import asyncio

import pytest

from aioslsk._util.tasks import run_to_completion


class TestRunToCompletion:
    async def test_it_returns_the_result(self):
        async def make() -> int:
            await asyncio.sleep(0)
            return 7

        assert await run_to_completion(make()) == 7

    async def test_it_raises_what_the_coroutine_raised(self):
        async def fail() -> None:
            raise OSError("taken")

        with pytest.raises(OSError, match="taken"):
            await run_to_completion(fail())

    async def test_a_cancelled_caller_waits_and_discards_the_result(self):
        gate = asyncio.Event()
        discarded: list[str] = []

        async def make() -> str:
            await gate.wait()
            return 'socket'

        caller = asyncio.ensure_future(run_to_completion(make(), discard=discarded.append))
        await asyncio.sleep(0)

        caller.cancel()
        await asyncio.sleep(0)
        assert not caller.done()  # it is waiting for the coroutine
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await caller

        assert discarded == ['socket']

    async def test_a_cancelled_caller_is_cancelled_also_when_it_fails(self):
        gate = asyncio.Event()

        async def fail() -> None:
            await gate.wait()
            raise OSError("taken")

        caller = asyncio.ensure_future(run_to_completion(fail()))
        await asyncio.sleep(0)
        caller.cancel()
        gate.set()

        with pytest.raises(asyncio.CancelledError):
            await caller

    async def test_a_cancel_that_repeats_does_not_leave_early(self):
        gate = asyncio.Event()

        async def make() -> int:
            await gate.wait()
            return 1

        caller = asyncio.ensure_future(run_to_completion(make()))
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)

        assert not caller.done()
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
