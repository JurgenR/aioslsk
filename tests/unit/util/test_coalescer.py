"""One request in flight per key"""

import asyncio
import gc
import warnings

import pytest

from aioslsk._util.clock import ManualClock
from aioslsk._util.coalescer import Coalescer
from aioslsk._util.tasks import ScopeClosedError, TaskScope
from tests.waiting import let_the_loop_run


@pytest.fixture
def coalescer(scope: TaskScope) -> Coalescer[str, int]:
    return Coalescer(scope)


async def test_callers_for_a_key_share_one_request(coalescer: Coalescer[str, int]):
    calls = 0
    release = asyncio.Event()

    async def request() -> int:
        nonlocal calls
        calls += 1
        await release.wait()
        return 7

    callers = [asyncio.ensure_future(coalescer.run('a', request)) for _ in range(3)]
    await let_the_loop_run()
    release.set()

    assert await asyncio.gather(*callers) == [7, 7, 7]
    assert calls == 1
    assert len(coalescer) == 0


async def test_a_request_in_flight_can_be_asked_for(coalescer: Coalescer[str, int]):
    release = asyncio.Event()

    async def request() -> int:
        await release.wait()
        return 7

    caller = asyncio.ensure_future(coalescer.run('a', request))
    await let_the_loop_run()

    assert 'a' in coalescer
    assert 'b' not in coalescer
    release.set()
    await caller
    assert 'a' not in coalescer


async def test_an_error_reaches_every_caller_and_is_not_a_failure_of_the_scope(coalescer: Coalescer[str, int]):
    release = asyncio.Event()

    async def request() -> int:
        await release.wait()
        raise TimeoutError("slow")

    callers = [asyncio.ensure_future(coalescer.run('a', request)) for _ in range(2)]
    await let_the_loop_run()
    release.set()

    results = await asyncio.gather(*callers, return_exceptions=True)
    assert all(isinstance(result, TimeoutError) for result in results)


async def test_a_caller_that_leaves_does_not_stop_the_request(coalescer: Coalescer[str, int]):
    release = asyncio.Event()

    async def request() -> int:
        await release.wait()
        return 1

    leaving = asyncio.ensure_future(coalescer.run('a', request))
    staying = asyncio.ensure_future(coalescer.run('a', request))
    await let_the_loop_run()

    leaving.cancel()
    release.set()

    assert await staying == 1


async def test_a_closed_scope_does_not_leave_a_coroutine_that_nobody_awaits(clock: ManualClock):
    scope = TaskScope('closed', strict=True, clock=clock)
    coalescer: Coalescer[str, int] = Coalescer(scope)
    await scope.close(1)

    async def request() -> int:
        return 1

    with warnings.catch_warnings():
        warnings.simplefilter('error')
        with pytest.raises(ScopeClosedError):
            await coalescer.run('a', request)
        gc.collect()

    assert len(coalescer) == 0


class TestWaiting:
    async def test_nothing_to_wait_for(self, coalescer: Coalescer[str, int]):
        assert await coalescer.wait('a') is None

    async def test_the_end_of_the_request_is_waited_for(self, coalescer: Coalescer[str, int]):
        release = asyncio.Event()

        async def request() -> int:
            await release.wait()
            return 7

        caller = asyncio.ensure_future(coalescer.run('a', request))
        await let_the_loop_run()
        waiter = asyncio.ensure_future(coalescer.wait('a'))
        await let_the_loop_run()
        assert not waiter.done()

        release.set()

        assert await waiter is None
        assert await caller == 7

    async def test_what_the_request_raised_is_returned(self, coalescer: Coalescer[str, int]):
        release = asyncio.Event()
        error = ValueError('no')

        async def request() -> int:
            await release.wait()
            raise error

        caller = asyncio.ensure_future(coalescer.run('a', request))
        await let_the_loop_run()
        waiter = asyncio.ensure_future(coalescer.wait('a'))
        await let_the_loop_run()
        release.set()

        assert await waiter is error
        with pytest.raises(ValueError):
            await caller

    async def test_a_cancelled_request_is_an_end(self, coalescer: Coalescer[str, int], scope: TaskScope):
        async def request() -> int:
            await asyncio.Event().wait()
            return 7

        caller = asyncio.ensure_future(coalescer.run('a', request))
        await let_the_loop_run()
        waiter = asyncio.ensure_future(coalescer.wait('a'))
        await let_the_loop_run()

        await scope.close(0)

        assert await waiter is None
        with pytest.raises(asyncio.CancelledError):
            await caller

    async def test_a_waiter_that_is_cancelled_leaves_the_request_alone(self, coalescer: Coalescer[str, int]):
        release = asyncio.Event()

        async def request() -> int:
            await release.wait()
            return 7

        caller = asyncio.ensure_future(coalescer.run('a', request))
        await let_the_loop_run()
        waiter = asyncio.ensure_future(coalescer.wait('a'))
        await let_the_loop_run()

        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()

        assert await caller == 7


async def test_a_request_that_is_started_is_in_flight_at_once(coalescer: Coalescer[str, int]):
    release = asyncio.Event()

    async def request() -> int:
        await release.wait()
        return 7

    coalescer.start('a', request)

    assert 'a' in coalescer
    caller = asyncio.ensure_future(coalescer.run('a', request))
    await let_the_loop_run()
    release.set()
    assert await caller == 7
    assert len(coalescer) == 0


async def test_a_request_that_is_started_and_fails_is_no_error_for_the_scope(coalescer: Coalescer[str, int]):
    async def request() -> int:
        raise ValueError("no")

    coalescer.start('a', request)
    await let_the_loop_run()

    assert len(coalescer) == 0


class TestUnused:
    async def test_a_request_that_nobody_waits_for_is_stopped(self, scope: TaskScope):
        coalescer: Coalescer[str, int] = Coalescer(scope, cancel_unused=True)
        ended: list[int] = []
        made: list[asyncio.Event] = []

        async def request() -> int:
            number, event = len(made), asyncio.Event()
            made.append(event)
            try:
                await event.wait()
                return number

            finally:
                ended.append(number)

        callers = [asyncio.ensure_future(coalescer.run('a', request)) for _ in range(2)]
        await let_the_loop_run()
        callers[0].cancel()
        await let_the_loop_run()
        assert ended == []

        callers[1].cancel()
        await asyncio.wait(callers)
        # A new one at once, that does not get the end of the one before it
        again = asyncio.ensure_future(coalescer.run('a', request))
        await let_the_loop_run()
        assert ended == [0]

        made[1].set()
        assert await again == 1
        assert len(coalescer) == 0
