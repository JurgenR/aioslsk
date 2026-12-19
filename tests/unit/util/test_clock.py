import asyncio

import pytest

from aioslsk._util.clock import ManualClock, SystemClock


class TestManualClock:
    async def test_time_does_not_move_by_itself(self, clock: ManualClock):
        start = clock.monotonic()
        await asyncio.sleep(0)
        assert clock.monotonic() == start

    async def test_sleep_wakes_when_time_has_advanced(self, clock: ManualClock):
        woke = []

        async def sleeper():
            await clock.sleep(60)
            woke.append(clock.monotonic())

        task = asyncio.create_task(sleeper())
        await clock.advance(59)
        assert not woke
        await clock.advance(1)
        assert woke == [60]
        await task

    async def test_timers_fire_in_order_with_time_set_to_their_deadline(self, clock: ManualClock):
        fired: list[tuple[str, float]] = []
        clock.call_later(30, lambda: fired.append(('b', clock.monotonic())))
        clock.call_later(10, lambda: fired.append(('a', clock.monotonic())))
        clock.call_later(30, lambda: fired.append(('c', clock.monotonic())))

        await clock.advance(100)

        assert fired == [('a', 10), ('b', 30), ('c', 30)]
        assert clock.monotonic() == 100

    async def test_timer_scheduled_by_a_timer_fires_inside_the_same_advance(self, clock: ManualClock):
        fired: list[float] = []

        def first():
            clock.call_later(5, lambda: fired.append(clock.monotonic()))

        clock.call_later(10, first)
        await clock.advance(20)

        assert fired == [15]

    async def test_cancelled_timer_does_not_fire(self, clock: ManualClock):
        fired: list[int] = []
        handle = clock.call_later(10, lambda: fired.append(1))
        handle.cancel()

        assert clock.pending_timers == 0
        await clock.advance(20)
        assert fired == []

    async def test_wall_time_follows_monotonic_time(self, clock: ManualClock):
        start = clock.time()
        await clock.advance(90)
        assert clock.time() == start + 90

    async def test_cannot_go_backwards(self, clock: ManualClock):
        with pytest.raises(ValueError):
            await clock.advance(-1)

    async def test_advance_to_next_moves_to_the_next_deadline(self, clock: ManualClock):
        fired: list[float] = []
        clock.call_later(7, lambda: fired.append(clock.monotonic()))

        assert await clock.advance_to_next() is True
        assert fired == [7]
        assert await clock.advance_to_next() is False

    async def test_cancelled_sleep_leaves_no_timer(self, clock: ManualClock):
        task = asyncio.create_task(clock.sleep(60))
        await clock.settle()
        assert clock.pending_timers == 1

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert clock.pending_timers == 0

    async def test_sleep_zero_only_yields(self, clock: ManualClock):
        await clock.sleep(0)
        await clock.sleep(-5)
        assert clock.monotonic() == 0


class TestTimeout:
    async def test_raises_timeout_error_when_the_block_takes_too_long(self, clock: ManualClock):
        async def block():
            async with clock.timeout(10):
                await clock.sleep(60)

        task = asyncio.create_task(block())
        await clock.advance(10)

        with pytest.raises(TimeoutError):
            await task
        assert clock.pending_timers == 0

    async def test_block_that_finishes_in_time_is_not_interrupted(self, clock: ManualClock):
        async def block():
            async with clock.timeout(10):
                await clock.sleep(5)
            return 'done'

        task = asyncio.create_task(block())
        await clock.advance(5)

        assert await task == 'done'
        assert clock.pending_timers == 0

    async def test_none_means_no_timeout(self, clock: ManualClock):
        async with clock.timeout(None):
            await clock.sleep(0)

        assert clock.pending_timers == 0

    async def test_outer_cancellation_wins_over_the_timeout(self, clock: ManualClock):
        async def block():
            async with clock.timeout(10):
                await clock.sleep(60)

        task = asyncio.create_task(block())
        await clock.settle()
        task.cancel()
        await clock.advance(10)

        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_wait_for_returns_result_or_times_out(self, clock: ManualClock):
        async def quick():
            await clock.sleep(1)
            return 42

        async def slow():
            await clock.sleep(100)

        quick_task = asyncio.create_task(clock.wait_for(quick(), 5))
        slow_task = asyncio.create_task(clock.wait_for(slow(), 5))
        await clock.advance(5)

        assert await quick_task == 42
        with pytest.raises(TimeoutError):
            await slow_task


class TestSystemClock:
    async def test_monotonic_never_goes_back(self):
        clock = SystemClock()
        first = clock.monotonic()
        assert clock.monotonic() >= first

    async def test_sleep_and_call_later_run(self):
        clock = SystemClock()
        fired = asyncio.Event()
        clock.call_later(0, fired.set)
        await clock.sleep(0)
        await asyncio.wait_for(fired.wait(), timeout=5)

    async def test_timeout_fires(self):
        clock = SystemClock()
        with pytest.raises(TimeoutError):
            async with clock.timeout(0.001):
                await asyncio.Event().wait()
