"""Ownership of tasks across nested scopes and shutdown

A scope that was closed has not necessarily released what its tasks hold. The
tasks that outlive the deadline stay reachable through every ancestor until
they have really finished
"""

import asyncio
from collections.abc import Iterator
import sys

import pytest

from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope


@pytest.fixture
def release() -> Iterator[asyncio.Event]:
    """Lets the stubborn tasks go at the end, also when a test fails"""
    event = asyncio.Event()
    yield event
    event.set()


async def stubborn(release: asyncio.Event) -> None:
    """Ignores every cancellation until released, like work holding a lock"""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        raise


async def close_with_deadline(scope: TaskScope, clock: ManualClock, timeout: float = 5) -> None:
    closer = asyncio.ensure_future(scope.close(timeout))
    await clock.advance(timeout)
    await closer


class TestChildKeepsOwnership:
    async def test_closed_child_stays_attached_while_a_task_runs(self, clock: ManualClock, release: asyncio.Event):
        root = TaskScope('root', clock=clock)
        child = root.child('transfer')
        child.spawn(stubborn(release), name='io', owning=True)
        await clock.settle()

        await close_with_deadline(child, clock)

        assert len(child.unfinished_owning) == 1
        assert len(root) == 1, "the root has to know about the task that is still running"

        # Closing the root also reports it
        await close_with_deadline(root, clock)
        assert len(root.unfinished_owning) == 1

        release.set()
        await clock.settle()
        assert len(root) == 0
        assert root.unfinished_owning == []

    async def test_grandchild(self, clock: ManualClock, release: asyncio.Event):
        root = TaskScope('root', clock=clock)
        grandchild = root.child('a').child('b')
        grandchild.spawn(stubborn(release), name='io', owning=True)
        await clock.settle()

        await close_with_deadline(grandchild, clock)
        assert len(root) == 1

        await close_with_deadline(root, clock)
        assert len(root.unfinished_owning) == 1

        release.set()
        await clock.settle()
        assert len(root) == 0

    async def test_child_detaches_when_its_last_task_finishes(self, clock: ManualClock, release: asyncio.Event):
        root = TaskScope('root', clock=clock)
        child = root.child('transfer')
        child.spawn(stubborn(release), name='io')
        await clock.settle()
        await close_with_deadline(child, clock)
        assert len(root._children) == 1

        release.set()
        await clock.settle()

        assert root._children == []
        await root.close(1)

    async def test_child_without_stragglers_detaches_at_once(self, clock: ManualClock):
        root = TaskScope('root', clock=clock)
        child = root.child('transfer')
        child.spawn(asyncio.Event().wait(), name='waiting')
        await clock.settle()

        await child.close(1)

        assert root._children == []
        await root.close(1)

    async def test_parent_and_child_close_concurrently(self, clock: ManualClock):
        root = TaskScope('root', clock=clock)
        child = root.child('transfer')
        for index in range(3):
            child.spawn(asyncio.Event().wait(), name=f'child-{index}')
            root.spawn(asyncio.Event().wait(), name=f'root-{index}')
        await clock.settle()

        await asyncio.gather(child.close(1), root.close(1), child.close(1))

        assert len(root) == 0
        assert root._children == []


class TestCloseFromInside:
    async def test_task_cannot_close_its_scope_when_another_started_the_close(self, clock: ManualClock):
        scope = TaskScope('s', clock=clock)
        errors: list[BaseException] = []

        async def worker() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                try:
                    await scope.close(10)
                except RuntimeError as exc:
                    errors.append(exc)

        scope.spawn(worker(), name='worker')
        await clock.settle()

        await close_with_deadline(scope, clock, 10)

        assert len(errors) == 1
        assert scope.unfinished == []

    async def test_task_of_a_descendant_cannot_close_an_ancestor(self, clock: ManualClock):
        root = TaskScope('root', clock=clock)
        child = root.child('c')
        errors: list[BaseException] = []

        async def worker() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                try:
                    await root.close(10)
                except RuntimeError as exc:
                    errors.append(exc)

        child.spawn(worker(), name='worker')
        await clock.settle()

        await close_with_deadline(root, clock, 10)

        assert len(errors) == 1


class TestStrictOutcome:
    async def test_concurrent_callers_see_the_same_outcome(self, clock: ManualClock):
        scope = TaskScope('s', strict=True, clock=clock)

        async def boom() -> None:
            raise ValueError("boom")

        scope.spawn(boom(), name='boom')
        await clock.settle()

        results = await asyncio.gather(scope.close(1), scope.close(1), return_exceptions=True)

        assert all(isinstance(result, ExceptionGroup) for result in results)
        assert [str(r.exceptions[0]) for r in results if isinstance(r, ExceptionGroup)] == ['boom', 'boom']

    async def test_a_later_close_gives_the_same_outcome(self, clock: ManualClock):
        scope = TaskScope('s', strict=True, clock=clock)

        async def boom() -> None:
            raise ValueError("boom")

        scope.spawn(boom(), name='boom')
        await clock.settle()

        with pytest.raises(ExceptionGroup):
            await scope.close(1)
        with pytest.raises(ExceptionGroup):
            await scope.close(1)

    async def test_failure_of_a_child_is_raised_once_by_the_parent(self, clock: ManualClock):
        root = TaskScope('root', strict=True, clock=clock)
        child = root.child('c')

        async def boom() -> None:
            raise ValueError("boom")

        child.spawn(boom(), name='boom')
        await clock.settle()

        with pytest.raises(ExceptionGroup):
            await child.close(1)

        await root.close(1)  # nothing is reported twice

    async def test_failure_of_a_straggler_after_the_close_reaches_the_parent(
        self, clock: ManualClock, release: asyncio.Event
    ):
        root = TaskScope('root', strict=True, clock=clock)
        child = root.child('c')

        async def fails_late() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
                raise ValueError("late") from None

        child.spawn(fails_late(), name='late')
        await clock.settle()
        await close_with_deadline(child, clock)

        release.set()
        await clock.settle()

        with pytest.raises(ExceptionGroup) as info:
            await root.close(1)
        assert [str(exc) for exc in info.value.exceptions] == ['late']


class TestEssentialTasksInStrictMode:
    async def test_unexpected_return_is_a_failure(self, clock: ManualClock):
        scope = TaskScope('s', strict=True, clock=clock)
        calls: list[BaseException | None] = []

        async def returns() -> None:
            return None

        scope.spawn(returns(), name='essential', on_failure=calls.append)
        await clock.settle()

        assert calls == [None]
        with pytest.raises(ExceptionGroup) as info:
            await scope.close(1)
        assert 'essential' in str(info.value.exceptions[0])

    async def test_failing_handler_is_a_failure(self, clock: ManualClock):
        scope = TaskScope('s', strict=True, clock=clock)

        def handler(exc: BaseException | None) -> None:
            raise KeyError("handler")

        async def returns() -> None:
            return None

        scope.spawn(returns(), name='essential', on_failure=handler)
        await clock.settle()

        with pytest.raises(ExceptionGroup) as info:
            await scope.close(1)
        assert any(isinstance(exc, KeyError) for exc in info.value.exceptions)

    async def test_lenient_scope_only_logs(self, clock: ManualClock):
        scope = TaskScope('s', strict=False, clock=clock)

        async def returns() -> None:
            return None

        scope.spawn(returns(), name='essential', on_failure=lambda exc: None)
        await clock.settle()
        await scope.close(1)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="asyncio.eager_task_factory exists from Python 3.12")
class TestEagerTaskFactory:
    async def test_scope_works_with_an_eager_task_factory(self, clock: ManualClock):
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            scope = TaskScope('s', strict=True, clock=clock)
            seen: list[str] = []

            async def work() -> None:
                seen.append('ran')
                await asyncio.Event().wait()

            task = scope.spawn(work(), name='work')
            assert seen == ['ran']  # eager: it ran up to its first await
            assert len(scope) == 1

            await scope.close(1)
            assert task.done()
            assert len(scope) == 0
        finally:
            loop.set_task_factory(previous)
