import asyncio

import pytest

from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk._util.timers import BackgroundTask, Timer


class TestTimer:
    async def test_runs_the_callback_once_after_the_delay(self, scope: TaskScope, clock: ManualClock):
        calls: list[float] = []

        async def callback() -> None:
            calls.append(clock.monotonic())

        timer = Timer(scope, 30, callback)
        timer.start()
        await clock.advance(29)
        assert calls == []
        assert timer.active

        await clock.advance(1)
        assert calls == [30]
        assert not timer.active

        await clock.advance(300)
        assert calls == [30]

    async def test_cancel_before_it_fires(self, scope: TaskScope, clock: ManualClock):
        calls: list[int] = []

        async def callback() -> None:
            calls.append(1)

        timer = Timer(scope, 30, callback)
        timer.start()
        timer.cancel()

        await clock.advance(60)
        assert calls == []
        assert not timer.active

    async def test_cancel_while_the_callback_runs(self, scope: TaskScope, clock: ManualClock):
        started = asyncio.Event()
        cancelled: list[bool] = []

        async def callback() -> None:
            started.set()
            try:
                await clock.sleep(1000)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        timer = Timer(scope, 1, callback)
        timer.start()
        await clock.advance(1)
        assert started.is_set()
        assert timer.active

        timer.cancel()
        await clock.settle()

        assert cancelled == [True]
        assert not timer.active

    async def test_reschedule_moves_the_deadline(self, scope: TaskScope, clock: ManualClock):
        calls: list[float] = []

        async def callback() -> None:
            calls.append(clock.monotonic())

        timer = Timer(scope, 10, callback)
        timer.start()
        await clock.advance(8)
        timer.reschedule()  # a keepalive: pushes it 10 seconds further
        await clock.advance(8)
        assert calls == []

        await clock.advance(2)
        assert calls == [18]

    async def test_reschedule_with_a_new_delay(self, scope: TaskScope, clock: ManualClock):
        calls: list[float] = []

        async def callback() -> None:
            calls.append(clock.monotonic())

        timer = Timer(scope, 10, callback)
        timer.start()
        timer.reschedule(3)
        await clock.advance(3)

        assert calls == [3]

    async def test_can_be_started_again_after_it_fired(self, scope: TaskScope, clock: ManualClock):
        calls: list[float] = []

        async def callback() -> None:
            calls.append(clock.monotonic())

        timer = Timer(scope, 5, callback)
        timer.start()
        await clock.advance(5)
        timer.start()
        await clock.advance(5)

        assert calls == [5, 10]

    async def test_closing_the_scope_ends_a_waiting_timer(self, clock: ManualClock):
        scope = TaskScope('test', strict=True, clock=clock)
        calls: list[int] = []

        async def callback() -> None:
            calls.append(1)

        timer = Timer(scope, 5, callback)
        timer.start()
        assert timer.active

        await scope.close(timeout=1)

        assert not timer.active
        assert clock.pending_timers == 0
        await clock.advance(60)
        assert calls == []

    async def test_start_in_a_closing_scope_does_nothing(self, clock: ManualClock):
        scope = TaskScope('test', strict=True, clock=clock)
        await scope.close(timeout=1)

        timer = Timer(scope, 5, _noop)
        timer.start()
        timer.reschedule()

        assert not timer.active
        assert clock.pending_timers == 0

    async def test_callbacks_of_one_timer_do_not_overlap(self, scope: TaskScope, clock: ManualClock):
        # The callback outlasts the delay it reschedules itself with
        active: list[int] = []
        most: list[int] = []
        calls: list[float] = []

        async def callback() -> None:
            calls.append(clock.monotonic())
            if len(calls) < 3:
                timer.reschedule()
            active.append(1)
            most.append(len(active))
            await clock.sleep(10)
            active.pop()

        timer = Timer(scope, 4, callback)
        timer.start()
        await clock.advance(80)

        assert calls == [4, 14, 24]
        assert max(most) == 1

    async def test_reschedule_from_outside_cancels_the_running_callback(self, scope: TaskScope, clock: ManualClock):
        cancelled: list[bool] = []
        calls: list[float] = []

        async def callback() -> None:
            calls.append(clock.monotonic())
            try:
                await clock.sleep(100)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        timer = Timer(scope, 5, callback)
        timer.start()
        await clock.advance(5)
        timer.reschedule()
        await clock.settle()
        assert cancelled == [True]

        await clock.advance(5)
        assert calls == [5, 10]

        timer.cancel()
        await clock.settle()

    async def test_reschedule_from_the_callback_keeps_the_callback_running(self, scope: TaskScope, clock: ManualClock):
        # The keepalive pattern: the callback moves its own timer and goes on
        calls: list[float] = []
        finished: list[float] = []

        async def callback() -> None:
            calls.append(clock.monotonic())
            timer.reschedule()
            await clock.sleep(5)
            finished.append(clock.monotonic())

        timer = Timer(scope, 30, callback)
        timer.start()

        await clock.advance(30)
        assert calls == [30]
        assert finished == []

        await clock.advance(5)
        assert finished == [35]

        # The rescheduled timer fires again
        await clock.advance(25)
        assert calls == [30, 60]
        await clock.advance(5)
        assert finished == [35, 65]

        timer.cancel()
        await clock.settle()

    async def test_cancel_from_the_callback_lets_it_finish(self, scope: TaskScope, clock: ManualClock):
        finished: list[bool] = []

        async def callback() -> None:
            timer.cancel()
            await clock.sleep(1)
            finished.append(True)

        timer = Timer(scope, 1, callback)
        timer.start()
        await clock.advance(1)
        await clock.advance(1)

        assert finished == [True]
        assert not timer.active


async def _noop() -> None:
    return None


class TestBackgroundTask:
    async def test_runs_every_interval(self, scope: TaskScope, clock: ManualClock):
        runs: list[float] = []

        async def job() -> None:
            runs.append(clock.monotonic())

        task = BackgroundTask(scope, 60, job)
        task.start()
        await clock.advance(0)
        assert runs == [0]

        await clock.advance(60)
        await clock.advance(60)
        assert runs == [0, 60, 120]

        task.cancel()
        await clock.settle()

    async def test_preempt_wait_delays_the_first_run(self, scope: TaskScope, clock: ManualClock):
        runs: list[float] = []

        async def job() -> None:
            runs.append(clock.monotonic())

        task = BackgroundTask(scope, 60, job, preempt_wait=True)
        task.start()
        await clock.advance(59)
        assert runs == []
        await clock.advance(1)
        assert runs == [60]

        task.cancel()
        await clock.settle()

    async def test_job_can_choose_the_next_wait(self, scope: TaskScope, clock: ManualClock):
        runs: list[float] = []

        async def job() -> float | None:
            runs.append(clock.monotonic())
            return 5 if len(runs) == 1 else None

        task = BackgroundTask(scope, 60, job)
        task.start()
        await clock.advance(5)
        await clock.advance(60)

        assert runs == [0, 5, 65]

        task.cancel()
        await clock.settle()

    async def test_interval_is_read_each_time(self, scope: TaskScope, clock: ManualClock):
        interval = [10.0]
        runs: list[float] = []

        async def job() -> None:
            runs.append(clock.monotonic())

        task = BackgroundTask(scope, lambda: interval[0], job)
        task.start()
        await clock.advance(10)
        interval[0] = 100
        await clock.advance(10)
        assert runs == [0, 10, 20]
        await clock.advance(99)
        assert runs == [0, 10, 20]
        await clock.advance(1)
        assert runs == [0, 10, 20, 120]

        task.cancel()
        await clock.settle()

    async def test_cancel_stops_it(self, scope: TaskScope, clock: ManualClock):
        runs: list[float] = []

        async def job() -> None:
            runs.append(clock.monotonic())

        task = BackgroundTask(scope, 10, job)
        task.start()
        await clock.advance(10)
        assert task.is_running()

        cancelled = task.cancel()
        assert cancelled is not None
        await asyncio.wait([cancelled])
        await clock.advance(100)

        assert runs == [0, 10]
        assert not task.is_running()

    async def test_start_twice_runs_one_task(self, scope: TaskScope, clock: ManualClock):
        runs: list[float] = []

        async def job() -> None:
            runs.append(clock.monotonic())

        task = BackgroundTask(scope, 10, job)
        task.start()
        task.start()
        await clock.advance(0)

        assert runs == [0]
        task.cancel()
        await clock.settle()

    async def test_a_failing_job_does_not_stop_the_task(self, clock: ManualClock, caplog: pytest.LogCaptureFixture):
        scope = TaskScope('lenient', strict=False, clock=clock)
        runs: list[float] = []

        async def job() -> None:
            runs.append(clock.monotonic())
            if len(runs) == 2:
                raise ValueError("boom")

        task = BackgroundTask(scope, 10, job, name='ping')
        task.start()
        await clock.advance(30)

        assert runs == [0, 10, 20, 30]
        assert task.is_running()
        assert "job of task ping failed" in caplog.text

        task.cancel()
        await scope.close(timeout=1)

    async def test_a_failing_job_ends_the_task_in_a_strict_scope(self, clock: ManualClock):
        scope = TaskScope('strict', strict=True, clock=clock)
        runs: list[float] = []

        async def job() -> None:
            runs.append(clock.monotonic())
            raise ValueError("boom")

        task = BackgroundTask(scope, 10, job)
        task.start()
        await clock.advance(30)

        assert runs == [0]
        assert not task.is_running()
        with pytest.raises(ExceptionGroup):
            await scope.close(timeout=1)

    async def test_restart_waits_for_the_cleanup_of_the_cancelled_task(self, scope: TaskScope, clock: ManualClock):
        events: list[str] = []

        async def job() -> None:
            events.append('job')
            try:
                await clock.sleep(1000)
            except asyncio.CancelledError:
                events.append('cleanup start')
                await clock.sleep(5)
                events.append('cleanup end')
                raise

        task = BackgroundTask(scope, 10, job)
        task.start()
        await clock.advance(0)
        task.cancel()
        task.start()

        await clock.advance(1)
        assert events == ['job', 'cleanup start'], "the new task must not run yet"

        await clock.advance(5)
        assert events == ['job', 'cleanup start', 'cleanup end', 'job']

        task.cancel()
        await clock.advance(5)
