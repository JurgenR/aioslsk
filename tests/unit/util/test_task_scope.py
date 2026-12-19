import asyncio
import contextvars
import logging

import pytest

from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import ScopeClosedError, TaskScope, dispatch_active
from tests.cancel_injection import cancel_at_every_step


async def never() -> None:
    await asyncio.Event().wait()


class TestSpawn:
    async def test_runs_the_task_and_forgets_it_when_done(self, scope: TaskScope):
        async def work() -> int:
            return 7

        task = scope.spawn(work(), name='work')
        assert len(scope) == 1
        assert await task == 7
        await asyncio.sleep(0)
        assert len(scope) == 0

    async def test_task_name_includes_the_scope(self, scope: TaskScope):
        task = scope.spawn(never(), name='reader')
        assert task.get_name() == 'test/reader'

    async def test_spawn_after_close_started_raises_and_does_not_leak_the_coroutine(self, scope: TaskScope):
        await scope.close(timeout=1)

        # A never-awaited coroutine would be an error: ResourceWarning/RuntimeWarning are errors in this suite
        with pytest.raises(ScopeClosedError):
            scope.spawn(never(), name='late')

    async def test_spawn_during_close_raises(self, scope: TaskScope):
        raised: list[bool] = []

        async def spawner() -> None:
            try:
                await never()
            finally:
                try:
                    scope.spawn(never(), name='from-cleanup')
                except ScopeClosedError:
                    raised.append(True)

        scope.spawn(spawner(), name='spawner')
        await asyncio.sleep(0)
        await scope.close(timeout=1)

        assert raised == [True]

    async def test_task_starts_with_the_dispatch_flag_cleared(self, scope: TaskScope):
        seen: list[bool] = []

        async def handler_spawned() -> None:
            seen.append(dispatch_active.get())

        async def handler() -> None:
            # What the router does around a handler
            token = dispatch_active.set(True)
            try:
                seen.append(dispatch_active.get())
                await scope.spawn(handler_spawned(), name='child')
            finally:
                dispatch_active.reset(token)

        await asyncio.create_task(handler(), context=contextvars.copy_context())

        assert seen == [True, False]


class TestFailures:
    async def test_failure_of_one_task_does_not_stop_the_others(self, caplog):
        scope = TaskScope('test', strict=False)

        async def boom() -> None:
            raise ValueError("boom")

        sibling = scope.spawn(never(), name='sibling')
        with caplog.at_level(logging.ERROR, logger='aioslsk._util.tasks'):
            failing = scope.spawn(boom(), name='boom')
            await asyncio.wait([failing])
            await asyncio.sleep(0)

        assert not sibling.done()
        assert any('test/boom' in record.getMessage() for record in caplog.records)

        await scope.close(timeout=1)

    async def test_strict_mode_raises_the_failures_from_close(self):
        scope = TaskScope('test', strict=True)

        async def boom(message: str) -> None:
            raise ValueError(message)

        await asyncio.wait([scope.spawn(boom('one'), name='one'), scope.spawn(boom('two'), name='two')])

        with pytest.raises(ExceptionGroup) as info:
            await scope.close(timeout=1)

        assert sorted(str(exc) for exc in info.value.exceptions) == ['one', 'two']

    async def test_cancelled_tasks_are_not_failures(self):
        scope = TaskScope('test', strict=True)
        scope.spawn(never(), name='forever')
        await asyncio.sleep(0)

        await scope.close(timeout=1)

    async def test_failures_of_children_are_raised_by_the_parent(self):
        scope = TaskScope('test', strict=True)
        child = scope.child('child')

        async def boom() -> None:
            raise ValueError("in child")

        await asyncio.wait([child.spawn(boom(), name='boom')])

        with pytest.raises(ExceptionGroup):
            await scope.close(timeout=1)


class TestEssentialTasks:
    async def test_failure_handler_gets_the_exception(self, scope: TaskScope, caplog):
        handled: list[BaseException | None] = []

        async def boom() -> None:
            raise ValueError("reader died")

        with caplog.at_level(logging.ERROR):
            task = scope.spawn(boom(), name='reader', on_failure=handled.append)
            await asyncio.wait([task])
            await asyncio.sleep(0)

        assert len(handled) == 1
        assert isinstance(handled[0], ValueError)
        scope.strict = False  # the failure was the point of the test

    async def test_failure_handler_is_told_when_the_task_returns_while_the_scope_is_open(
        self, scope: TaskScope, caplog
    ):
        handled: list[BaseException | None] = []

        async def returns() -> None:
            return None

        with caplog.at_level(logging.ERROR):
            await asyncio.wait([scope.spawn(returns(), name='keepalive', on_failure=handled.append)])
            await asyncio.sleep(0)

        assert handled == [None]
        scope.strict = False  # the unexpected return was the point of the test

    async def test_failure_handler_is_not_called_when_the_scope_closes(self, scope: TaskScope):
        handled: list[BaseException | None] = []
        scope.spawn(never(), name='reader', on_failure=handled.append)
        await asyncio.sleep(0)

        await scope.close(timeout=1)

        assert handled == []

    async def test_failing_handler_is_logged_not_raised(self, scope: TaskScope, caplog):
        def bad_handler(_exc: BaseException | None) -> None:
            raise RuntimeError("handler broke")

        async def returns() -> None:
            return None

        with caplog.at_level(logging.ERROR):
            await asyncio.wait([scope.spawn(returns(), name='essential', on_failure=bad_handler)])
            await asyncio.sleep(0)

        assert any('failure handler' in record.getMessage() for record in caplog.records)
        scope.strict = False  # the failures were the point of the test


class TestClose:
    async def test_cancels_the_tasks_and_waits_for_them(self, scope: TaskScope):
        cleaned: list[str] = []

        async def worker(name: str) -> None:
            try:
                await never()
            finally:
                cleaned.append(name)

        scope.spawn(worker('a'), name='a')
        scope.spawn(worker('b'), name='b')
        await asyncio.sleep(0)

        await scope.close(timeout=1)

        assert sorted(cleaned) == ['a', 'b']
        assert len(scope) == 0

    async def test_close_is_idempotent(self, scope: TaskScope):
        scope.spawn(never(), name='a')
        await asyncio.sleep(0)

        await scope.close(timeout=1)
        await scope.close(timeout=1)

    async def test_concurrent_close_calls_wait_for_the_same_close(self, scope: TaskScope):
        order: list[str] = []
        gate = asyncio.Event()

        async def slow_cleanup() -> None:
            try:
                await never()
            finally:
                await gate.wait()
                order.append('cleaned')

        scope.spawn(slow_cleanup(), name='slow')
        await asyncio.sleep(0)

        async def closer(label: str) -> None:
            await scope.close(timeout=10)
            order.append(label)

        first = asyncio.create_task(closer('first'))
        second = asyncio.create_task(closer('second'))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert order == []

        gate.set()
        await asyncio.gather(first, second)

        assert order[0] == 'cleaned'
        assert sorted(order[1:]) == ['first', 'second']

    async def test_a_task_cannot_close_its_own_scope(self, scope: TaskScope):
        async def closes_itself() -> None:
            await scope.close(timeout=1)

        task = scope.spawn(closes_itself(), name='suicide')
        with pytest.raises(RuntimeError, match='own scope'):
            await task

        scope.strict = False

    async def test_a_child_task_cannot_close_the_parent_scope(self, scope: TaskScope):
        child = scope.child('child')

        async def closes_parent() -> None:
            await scope.close(timeout=1)

        with pytest.raises(RuntimeError, match='own scope'):
            await child.spawn(closes_parent(), name='suicide')

        scope.strict = False
        child.strict = False

    async def test_closing_the_parent_closes_the_children(self, scope: TaskScope):
        child = scope.child('peers')
        grandchild = child.child('conn')
        tasks = [
            scope.spawn(never(), name='a'),
            child.spawn(never(), name='b'),
            grandchild.spawn(never(), name='c'),
        ]
        await asyncio.sleep(0)
        assert len(scope) == 3

        await scope.close(timeout=1)

        assert all(task.cancelled() for task in tasks)
        assert len(scope) == 0
        with pytest.raises(ScopeClosedError):
            child.spawn(never(), name='late')

    async def test_a_child_can_be_closed_alone(self, scope: TaskScope):
        child = scope.child('peer')
        in_child = child.spawn(never(), name='b')
        in_parent = scope.spawn(never(), name='a')
        await asyncio.sleep(0)

        await child.close(timeout=1)

        assert in_child.cancelled()
        assert not in_parent.done()
        assert len(scope) == 1

    async def test_cannot_create_a_child_of_a_closed_scope(self, scope: TaskScope):
        await scope.close(timeout=1)

        with pytest.raises(ScopeClosedError):
            scope.child('late')

    async def test_a_caller_that_is_cancelled_does_not_stop_the_close(self, scope: TaskScope):
        cleaned = asyncio.Event()
        gate = asyncio.Event()

        async def worker() -> None:
            try:
                await never()
            finally:
                await gate.wait()
                cleaned.set()

        scope.spawn(worker(), name='worker')
        await asyncio.sleep(0)

        closer = asyncio.create_task(scope.close(timeout=10))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        closer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closer

        gate.set()
        await scope.close(timeout=10)  # joins the close that is already running
        assert cleaned.is_set()


class TestCloseDeadline:
    async def test_task_that_ignores_the_cancel_is_logged_and_left(self, clock: ManualClock, caplog):
        scope = TaskScope('test', clock=clock)
        release = asyncio.Event()

        async def stubborn() -> None:
            while not release.is_set():
                try:
                    await asyncio.wait_for(release.wait(), timeout=100)
                except asyncio.CancelledError:
                    pass  # swallows the cancel

        task = scope.spawn(stubborn(), name='stubborn')
        await asyncio.sleep(0)

        with caplog.at_level(logging.ERROR, logger='aioslsk._util.tasks'):
            closing = asyncio.create_task(scope.close(timeout=5))
            await clock.advance(5)
            await closing

        assert not task.done()
        assert scope.unfinished == [task]
        assert any('test/stubborn' in record.getMessage() for record in caplog.records)

        release.set()
        await asyncio.wait([task])
        assert scope.unfinished == []

    async def test_owning_tasks_are_told_apart(self, clock: ManualClock, caplog):
        scope = TaskScope('test', clock=clock)
        release = asyncio.Event()

        async def stubborn() -> None:
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass

        owning = scope.spawn(stubborn(), name='holds-lock', owning=True)
        plain = scope.spawn(stubborn(), name='callback')
        await asyncio.sleep(0)

        with caplog.at_level(logging.ERROR, logger='aioslsk._util.tasks'):
            closing = asyncio.create_task(scope.close(timeout=5))
            await clock.advance(5)
            await closing

        assert set(scope.unfinished) == {owning, plain}
        assert scope.unfinished_owning == [owning]

        release.set()
        await asyncio.wait([owning, plain])

    async def test_close_returns_as_soon_as_the_tasks_are_done(self, clock: ManualClock):
        scope = TaskScope('test', clock=clock)
        scope.spawn(never(), name='a')
        await asyncio.sleep(0)

        await scope.close(timeout=3600)

        assert clock.monotonic() == 0
        assert clock.pending_timers == 0


class TestCancellationInjection:
    """Cancel an operation at each of its suspension points

    Afterwards the scope has to be empty and nothing locked
    """

    async def test_spawn_wait_and_close(self):
        scopes: list[TaskScope] = []

        async def operation() -> None:
            scope = TaskScope('op', strict=True)
            scopes.append(scope)
            lock = asyncio.Lock()

            async def job() -> None:
                async with lock:
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)

            try:
                task = scope.spawn(job(), name='job')
                await asyncio.sleep(0)
                await task
            finally:
                await scope.close(timeout=1)

        async def check(_steps: int) -> None:
            for scope in scopes:
                assert len(scope) == 0
            scopes.clear()

        points = await cancel_at_every_step(operation, check)
        assert points >= 3

    async def test_close_itself_cancelled_at_every_step(self):
        scopes: list[TaskScope] = []

        async def operation() -> None:
            scope = TaskScope('op', strict=True)
            scopes.append(scope)
            child = scope.child('child')
            child.spawn(never(), name='a')
            scope.spawn(never(), name='b')
            await asyncio.sleep(0)
            await scope.close(timeout=1)

        async def check(_steps: int) -> None:
            # The caller may be cancelled, the close it started still completes
            for scope in scopes:
                for _ in range(10):
                    await asyncio.sleep(0)
                await scope.close(timeout=1)
                assert len(scope) == 0
            scopes.clear()

        assert await cancel_at_every_step(operation, check) >= 2
