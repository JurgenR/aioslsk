"""Work in a thread that a manual clock waits for"""

import asyncio
import threading

from aioslsk._util import thread_work
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import run_uninterruptible


class TestTracking:
    async def test_work_is_counted_until_its_future_is_done(self):
        future: asyncio.Future[None] = asyncio.Future()

        thread_work.track(future)
        assert thread_work.pending() == 1
        future.set_result(None)
        await asyncio.sleep(0)

        assert thread_work.pending() == 0

    async def test_a_cancelled_future_is_not_counted_any_more(self):
        future: asyncio.Future[None] = asyncio.Future()
        thread_work.track(future)

        future.cancel()
        await asyncio.sleep(0)

        assert thread_work.pending() == 0


class TestSettle:
    async def test_the_clock_waits_for_the_thread(self, clock: ManualClock):
        release = threading.Event()
        done: list[bool] = []

        def job() -> None:
            assert release.wait(10)
            done.append(True)

        task = asyncio.ensure_future(run_uninterruptible(None, job))
        threading.Timer(0.05, release.set).start()
        await asyncio.sleep(0)

        await clock.settle()

        assert done == [True]
        await task

    async def test_it_does_not_wait_when_it_is_told_not_to(self, clock: ManualClock):
        clock.wait_for_threads = False
        release = threading.Event()
        task = asyncio.ensure_future(run_uninterruptible(None, lambda: release.wait(10)))
        await asyncio.sleep(0)

        await clock.settle()

        assert not task.done()
        release.set()
        await task

    async def test_nothing_in_a_thread_is_nothing_to_wait_for(self, clock: ManualClock):
        await clock.settle()


class TestSettleLongChains:
    async def test_a_chain_longer_than_the_rounds_is_followed(self, clock: ManualClock):
        steps: list[int] = []

        async def chain(count: int) -> None:
            for index in range(count):
                steps.append(index)
                await asyncio.sleep(0)

        task = asyncio.ensure_future(chain(clock.settle_rounds * 4))

        await clock.settle()

        assert task.done()
        assert len(steps) == clock.settle_rounds * 4
