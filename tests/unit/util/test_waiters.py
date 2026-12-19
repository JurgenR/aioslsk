import asyncio

import pytest

from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import dispatch_active
from aioslsk._util.waiters import HandlerAwaitError, KeyedWaiters, wait_first
from tests.cancel_injection import cancel_at_every_step


@pytest.fixture
def waiters(clock: ManualClock, leaks) -> KeyedWaiters[str, int]:
    registry: KeyedWaiters[str, int] = KeyedWaiters(clock)
    leaks.track('waiters', registry)
    return registry


class TestKeyedWaiters:
    async def test_resolve_wakes_the_waiter_with_the_value(self, waiters: KeyedWaiters[str, int]):
        async with waiters.expect('alice') as expectation:
            assert waiters.resolve('alice', 5) == 1
            assert await expectation.wait() == 5

    async def test_all_waiters_of_a_key_are_woken(self, waiters: KeyedWaiters[str, int]):
        async def wait() -> int:
            async with waiters.expect('alice') as expectation:
                return await expectation.wait(timeout=10)

        tasks = [asyncio.create_task(wait()) for _ in range(3)]
        await asyncio.sleep(0)
        assert len(waiters) == 3

        assert waiters.resolve('alice', 9) == 3
        assert await asyncio.gather(*tasks) == [9, 9, 9]

    async def test_other_keys_are_not_woken(self, waiters: KeyedWaiters[str, int], clock: ManualClock):
        async with waiters.expect('alice') as expectation:
            assert waiters.resolve('bob', 1) == 0

            with pytest.raises(TimeoutError):
                task = asyncio.create_task(expectation.wait(timeout=5))
                await clock.advance(5)
                await task

    async def test_value_that_arrives_before_wait_is_not_lost(self, waiters: KeyedWaiters[str, int]):
        async with waiters.expect('alice') as expectation:
            # Registered first, then sent: the reply can come before anyone awaits
            waiters.resolve('alice', 1)
            await asyncio.sleep(0)
            assert await expectation.wait() == 1

    async def test_entry_is_removed_when_the_block_exits(self, waiters: KeyedWaiters[str, int]):
        async with waiters.expect('alice'):
            assert 'alice' in waiters

        assert 'alice' not in waiters
        assert len(waiters) == 0

    async def test_entry_is_removed_when_the_block_raises(self, waiters: KeyedWaiters[str, int]):
        with pytest.raises(KeyError):
            async with waiters.expect('alice'):
                raise KeyError('x')

        assert len(waiters) == 0

    async def test_timeout(self, waiters: KeyedWaiters[str, int], clock: ManualClock):
        async def wait() -> int:
            async with waiters.expect('alice') as expectation:
                return await expectation.wait(timeout=10)

        task = asyncio.create_task(wait())
        await clock.advance(10)

        with pytest.raises(TimeoutError):
            await task
        assert len(waiters) == 0

    async def test_late_reply_after_a_timeout_wakes_nobody(self, waiters: KeyedWaiters[str, int], clock: ManualClock):
        async def wait() -> int:
            async with waiters.expect('alice') as expectation:
                return await expectation.wait(timeout=10)

        task = asyncio.create_task(wait())
        await clock.advance(10)
        with pytest.raises(TimeoutError):
            await task

        assert waiters.resolve('alice', 1) == 0

    async def test_resolve_skips_waiters_that_are_done(self, waiters: KeyedWaiters[str, int]):
        async with waiters.expect('alice') as first, waiters.expect('alice') as second:
            assert waiters.resolve('alice', 1) == 2
            assert waiters.resolve('alice', 2) == 0
            assert await first.wait() == 1
            assert await second.wait() == 1

    async def test_fail_raises_in_the_waiter(self, waiters: KeyedWaiters[str, int]):
        async with waiters.expect('alice') as expectation:
            assert waiters.fail('alice', ConnectionError("closed")) == 1
            with pytest.raises(ConnectionError):
                await expectation.wait()

    async def test_fail_all_fails_every_key(self, waiters: KeyedWaiters[str, int]):
        async with waiters.expect('alice') as alice, waiters.expect('bob') as bob:
            assert waiters.fail_all(ConnectionError("closed")) == 2
            for expectation in (alice, bob):
                with pytest.raises(ConnectionError):
                    await expectation.wait()

    async def test_failure_that_nobody_waited_for_is_not_reported_as_unretrieved(self, waiters: KeyedWaiters[str, int]):
        async with waiters.expect('alice'):
            waiters.fail('alice', ConnectionError("closed"))
        # Garbage collection would log "exception was never retrieved" (an error here)

    async def test_wait_outside_the_block_is_refused(self, waiters: KeyedWaiters[str, int]):
        expectation = waiters.expect('alice')
        with pytest.raises(RuntimeError):
            await expectation.wait()
        expectation._future.cancel()


class TestCancellationInjection:
    async def test_cancel_at_every_step_leaves_nothing_registered(self, waiters: KeyedWaiters[str, int], clock):
        async def operation() -> int:
            async with waiters.expect('alice') as expectation:
                await asyncio.sleep(0)
                waiters.resolve('alice', 3)
                await asyncio.sleep(0)
                return await expectation.wait(timeout=10)

        def check(_steps: int) -> None:
            assert len(waiters) == 0
            assert clock.pending_timers == 0

        assert await cancel_at_every_step(operation, check) >= 3

    async def test_cancel_while_waiting_for_a_reply_that_never_comes(self, waiters, clock):
        async def operation() -> int:
            async with waiters.expect('alice') as expectation:
                return await expectation.wait(timeout=10)

        def check(_steps: int) -> None:
            assert len(waiters) == 0
            assert clock.pending_timers == 0

        async def step() -> None:
            await clock.advance(1)

        # Times out after ten steps: every step before that is a cancellation point in the wait
        assert await cancel_at_every_step(_expect_timeout(operation), check, step=step) >= 10


def _expect_timeout(operation):
    async def wrapped() -> None:
        try:
            await operation()
        except TimeoutError:
            pass

    return wrapped


class TestTimeoutEndsTheExpectation:
    async def test_a_response_after_the_timeout_is_not_consumed(self, clock: ManualClock):
        waiters: KeyedWaiters[str, int] = KeyedWaiters(clock)

        async with waiters.expect('alice') as first:
            task = asyncio.ensure_future(first.wait(timeout=5))
            await clock.advance(5)
            with pytest.raises(TimeoutError):
                await task

            # The caller retries inside the same block: a new expectation is
            # made for the new request, the old one has to stay out of it
            assert len(waiters) == 0
            async with waiters.expect('alice') as second:
                assert waiters.resolve('alice', 7) == 1
                assert await second.wait(timeout=5) == 7

    async def test_waiting_again_after_a_timeout_raises(self, clock: ManualClock):
        waiters: KeyedWaiters[str, int] = KeyedWaiters(clock)

        async with waiters.expect('alice') as waiter:
            task = asyncio.ensure_future(waiter.wait(timeout=1))
            await clock.advance(1)
            with pytest.raises(TimeoutError):
                await task

            with pytest.raises(TimeoutError):
                await waiter.wait(timeout=1)

    async def test_expectation_cannot_be_entered_twice(self, clock: ManualClock):
        waiters: KeyedWaiters[str, int] = KeyedWaiters(clock)
        waiter = waiters.expect('alice')

        async with waiter:
            pass

        with pytest.raises(RuntimeError):
            async with waiter:
                pass
        assert len(waiters) == 0


class TestWaitFirst:
    async def test_the_first_to_be_resolved_wins(self, clock: ManualClock):
        waiters: KeyedWaiters[str, int] = KeyedWaiters(clock)

        async with waiters.expect('a') as a, waiters.expect('b') as b:
            waiters.resolve('b', 2)

            winner, value = await wait_first(a, b, timeout=5)

        assert (winner, value) == (b, 2)

    async def test_a_failure_is_raised(self, clock: ManualClock):
        waiters: KeyedWaiters[str, int] = KeyedWaiters(clock)

        async with waiters.expect('a') as a, waiters.expect('b') as b:
            waiters.fail('a', ConnectionError('lost'))

            with pytest.raises(ConnectionError):
                await wait_first(a, b, timeout=5)

    async def test_timeout(self, clock: ManualClock):
        waiters: KeyedWaiters[str, int] = KeyedWaiters(clock)

        async with waiters.expect('a') as a, waiters.expect('b') as b:
            task = asyncio.create_task(wait_first(a, b, timeout=5))
            await clock.settle()
            await clock.advance(5)

            with pytest.raises(TimeoutError):
                await task

        assert len(waiters) == 0

    async def test_a_handler_may_not_wait(self, clock: ManualClock):
        waiters: KeyedWaiters[str, int] = KeyedWaiters(clock, strict=True)
        token = dispatch_active.set(True)
        try:
            async with waiters.expect('a') as a:
                with pytest.raises(HandlerAwaitError):
                    await wait_first(a, timeout=5)
        finally:
            dispatch_active.reset(token)

    async def test_needs_something_to_wait_for(self):
        with pytest.raises(ValueError):
            await wait_first()
