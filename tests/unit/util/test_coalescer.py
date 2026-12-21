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
