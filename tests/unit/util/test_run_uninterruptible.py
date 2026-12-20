import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import threading
from collections.abc import Iterator

import pytest

from aioslsk._util.tasks import run_uninterruptible
from tests.cancel_injection import cancel_at_every_step


@pytest.fixture
def executor() -> Iterator[ThreadPoolExecutor]:
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='test-io')
    yield pool
    pool.shutdown(wait=True)


class Worker:
    """A function for the thread that waits until the test lets it finish"""

    def __init__(self, fail: bool = False) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.fail = fail

    def __call__(self, value: int) -> int:
        self.started.set()
        assert self.release.wait(timeout=10)
        self.finished.set()
        if self.fail:
            raise OSError("disk on fire")
        return value * 2


async def wait_for_event(event: threading.Event) -> None:
    while not event.is_set():
        await asyncio.sleep(0)


class TestRunUninterruptible:
    async def test_returns_the_result(self, executor):
        assert await run_uninterruptible(executor, lambda x: x + 1, 41) == 42

    async def test_raises_what_the_function_raises(self, executor):
        def boom() -> None:
            raise OSError("nope")

        with pytest.raises(OSError, match="nope"):
            await run_uninterruptible(executor, boom)

    async def test_uses_the_default_executor_when_none_is_given(self):
        assert await run_uninterruptible(None, len, 'abc') == 3

    async def test_lock_stays_held_until_the_thread_is_done(self, executor):
        lock = asyncio.Lock()
        worker = Worker()

        async def holder():
            async with lock:
                await run_uninterruptible(executor, worker, 1)

        task = asyncio.create_task(holder())
        await wait_for_event(worker.started)

        task.cancel()
        for _ in range(10):
            await asyncio.sleep(0)

        # Plain to_thread would have released the lock by now
        assert lock.locked()
        assert not task.done()

        worker.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert worker.finished.is_set()
        assert not lock.locked()

    async def test_repeated_cancels_do_not_end_the_wait(self, executor):
        worker = Worker()
        task = asyncio.create_task(run_uninterruptible(executor, worker, 1))
        await wait_for_event(worker.started)

        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()

        worker.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert worker.finished.is_set()

    async def test_timeout_is_reported_after_the_thread_finished(self, executor, clock):
        lock = asyncio.Lock()
        worker = Worker()
        clock.wait_for_threads = False  # the thread is blocked on purpose

        async def op():
            async with clock.timeout(5):
                async with lock:
                    await run_uninterruptible(executor, worker, 1)

        task = asyncio.create_task(op())
        await wait_for_event(worker.started)
        await clock.advance(5)
        assert lock.locked()
        assert not task.done()

        worker.release.set()
        with pytest.raises(TimeoutError):
            await task

        assert worker.finished.is_set()
        assert not lock.locked()

    async def test_failure_of_the_thread_is_logged_when_the_caller_was_cancelled(self, executor, caplog):
        worker = Worker(fail=True)
        task = asyncio.create_task(run_uninterruptible(executor, worker, 1))
        await wait_for_event(worker.started)
        task.cancel()
        await asyncio.sleep(0)
        worker.release.set()

        with caplog.at_level(logging.ERROR, logger='aioslsk._util.tasks'):
            with pytest.raises(asyncio.CancelledError):
                await task

        assert any(
            'failed while its caller was cancelled' in record.getMessage()
            and record.exc_info is not None
            and isinstance(record.exc_info[1], OSError)
            for record in caplog.records
        )

    async def test_failure_of_a_thread_that_is_already_done_is_logged_too(self, executor, caplog):
        worker = Worker(fail=True)

        task = asyncio.create_task(run_uninterruptible(executor, worker, 1))
        await wait_for_event(worker.started)
        # Block the loop until the thread is done: the loop has not been told yet when the cancel comes
        worker.release.set()
        assert worker.finished.wait(timeout=10)
        task.cancel()

        with caplog.at_level(logging.ERROR, logger='aioslsk._util.tasks'):
            with pytest.raises(asyncio.CancelledError):
                await task

        assert any('failed while its caller was cancelled' in record.getMessage() for record in caplog.records)

    async def test_cancel_at_every_step(self, executor):
        """Cancelling at any point: the lock is free afterwards, and when the
        thread was started it has finished
        """
        lock = asyncio.Lock()
        workers: list[Worker] = []

        async def operation():
            worker = Worker()
            worker.release.set()  # the thread does not wait: the point is where the cancel lands
            workers.append(worker)
            async with lock:
                await run_uninterruptible(executor, worker, 1)

        def check(_steps: int) -> None:
            assert not lock.locked()
            for worker in workers:
                # A thread that started is never abandoned
                assert worker.started.is_set() == worker.finished.is_set()
            workers.clear()

        # How many points there are depends on how fast the thread is
        assert await cancel_at_every_step(operation, check) >= 1

    async def test_cancel_at_every_step_while_the_thread_is_busy(self, executor):
        lock = asyncio.Lock()
        workers: list[Worker] = []

        async def operation():
            worker = Worker()
            workers.append(worker)
            async with lock:
                await run_uninterruptible(executor, worker, 1)

        async def release():
            # The cancel has been requested. A thread that was started keeps the lock held
            for worker in workers:
                for _ in range(5):
                    await asyncio.sleep(0)
                # Read in this order: a free lock is only fine if the thread is done
                held = lock.locked()
                if worker.started.is_set():
                    assert held or worker.finished.is_set()
                worker.release.set()

        def check(_steps: int) -> None:
            assert not lock.locked()
            for worker in workers:
                assert worker.started.is_set() == worker.finished.is_set()
            workers.clear()

        points = await cancel_at_every_step(operation, check, after_cancel=release, step=_step_and_release(workers))
        assert points >= 2


def _step_and_release(workers: list[Worker]):
    """One step of progress that also lets the operation's thread finish

    That way the operation can complete once it is not cancelled
    """

    async def step() -> None:
        await asyncio.sleep(0)
        for worker in workers:
            if worker.started.is_set():
                worker.release.set()

    return step
