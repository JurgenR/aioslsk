"""Checks after every test

After each test, nothing may be left behind:

* no task still running on the test's loop
* no thread that the test started
* no event loop that the test created and did not close
* no open file descriptor (Linux and macOS, elsewhere ``ResourceWarning`` is
  the only net) and no socket or file that is garbage collected unclosed
* nothing left in the registries a test tracked with ``leaks.track()``, and
  no timer on the manual clock

``ResourceWarning`` and never-awaited coroutines are errors (pyproject), and
asyncio runs in debug mode, so a slow callback or a blocking call on the loop
is reported. Fix the leak, do not loosen the fixture
"""

from __future__ import annotations

import asyncio
from asyncio import base_events
from collections.abc import AsyncIterator, Iterator
import gc
import inspect
import os
import threading
from typing import Any, Protocol
import weakref

import pytest
import pytest_asyncio

from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope


class SizedRegistry(Protocol):
    def __len__(self) -> int: ...


class Leaks:
    """Registries that must be empty when the test is over"""

    def __init__(self) -> None:
        self._registries: list[tuple[str, SizedRegistry]] = []

    def track(self, name: str, registry: SizedRegistry) -> None:
        """Checks after the test that ``len(registry) == 0``"""
        self._registries.append((name, registry))

    def problems(self) -> list[str]:
        return [f"{name} still holds {len(reg)} entries" for name, reg in self._registries if len(reg) != 0]


_LOOPS: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()
_ORIGINAL_LOOP_INIT = base_events.BaseEventLoop.__init__


def _tracking_loop_init(self: base_events.BaseEventLoop, *args: Any, **kwargs: Any) -> None:
    _ORIGINAL_LOOP_INIT(self, *args, **kwargs)
    _LOOPS.add(self)


# Every event loop is recorded when it is created. A loop that is kept alive
# without being closed is not a ResourceWarning and, where the open file
# descriptors cannot be listed (Windows), it would not be seen at all
if base_events.BaseEventLoop.__init__ is _ORIGINAL_LOOP_INIT:
    base_events.BaseEventLoop.__init__ = _tracking_loop_init  # type: ignore[method-assign]


def _open_loops() -> set[asyncio.AbstractEventLoop]:
    return {loop for loop in _LOOPS if not loop.is_closed()}


def _open_fds() -> set[int] | None:
    for directory in ('/proc/self/fd', '/dev/fd'):
        if os.path.isdir(directory):
            fds = set()
            for entry in os.listdir(directory):
                try:
                    os.fstat(int(entry))  # the listing itself holds one open
                except OSError:
                    continue
                fds.add(int(entry))
            return fds
    return None


def _describe_fd(fd: int) -> str:
    try:
        return f"{fd} -> {os.readlink(f'/proc/self/fd/{fd}')}"
    except OSError:
        return str(fd)


def _threads() -> set[threading.Thread]:
    return set(threading.enumerate())


@pytest.fixture
def leaks() -> Leaks:
    return Leaks()


@pytest_asyncio.fixture
async def _task_leak_check(leaks: Leaks) -> AsyncIterator[None]:
    """Runs on the test's own loop, so it can see the tasks

    Set up first and torn down last (see ``_leak_guard``): everything the
    fixtures of the test started has been stopped by then
    """
    yield

    for _ in range(10):  # let cancellations that are already requested finish
        await asyncio.sleep(0)

    current = asyncio.current_task()
    stray = [task for task in asyncio.all_tasks() if task is not current and not task.done()]
    problems = [f"task still running : {task.get_name()} {task!r}" for task in stray]
    problems += leaks.problems()
    for task in stray:
        task.cancel()  # so the loop does not have to, and does not warn at close

    assert not problems, "left behind by the test:\n  " + "\n  ".join(problems)


@pytest.fixture(autouse=True)
def _leak_guard(request: pytest.FixtureRequest) -> None:
    """Ask for the loop-side check, for tests that run on a loop

    The thread and file descriptor checks are in the hooks below: they have to
    run after the loop is closed
    """
    if inspect.iscoroutinefunction(request.function):
        request.getfixturevalue('_task_leak_check')


BASELINE = pytest.StashKey[tuple[set[threading.Thread], set[int] | None, set[asyncio.AbstractEventLoop]]]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Iterator[None]:
    item.stash[BASELINE] = (_threads(), _open_fds(), _open_loops())
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Iterator[None]:
    try:
        return (yield)  # all fixtures are finalised, the loop is closed
    finally:
        last_of_file = nextitem is None or nextitem.path != item.path
        check_threads_and_files(item, last_of_file=last_of_file)


def _collect(*, everything: bool) -> None:
    """Collect what the test dropped, which closes the files in it

    A collection looks at every object there is: the modules, the tests and what
    pytest remembers of them, which is more with every test that is added. So
    what is left after one is set aside, and the next one only looks at what was
    made since

    :param everything: also look at what was set aside, for what an earlier test
        made and a later one dropped
    """
    if everything:
        gc.unfreeze()

    gc.collect()
    gc.freeze()


def check_threads_and_files(item: pytest.Item, *, last_of_file: bool) -> None:
    if BASELINE not in item.stash:
        return

    threads_before, fds_before, loops_before = item.stash[BASELINE]

    leaked_threads = [
        thread for thread in _threads() - threads_before if thread.is_alive() and thread is not threading.main_thread()
    ]
    assert not leaked_threads, f"threads left running : {[thread.name for thread in leaked_threads]}"

    leaked_loops = _open_loops() - loops_before
    for loop in leaked_loops:
        loop.close()  # so it does not show up again in the tests that follow
    assert not leaked_loops, f"event loops left open : {len(leaked_loops)}"

    # Only when something is open, or at the end of a file.
    # Closing what was dropped without being closed raises the ResourceWarning now, inside
    # this test, where the warning filters turn it into an error. Without a way to list
    # descriptors (Windows) it always runs
    fds_after = _open_fds()
    if last_of_file or fds_before is None or fds_after != fds_before:
        _collect(everything=last_of_file)
        fds_after = _open_fds()

    if fds_before is not None and fds_after is not None:
        leaked_fds = sorted(fds_after - fds_before)
        assert not leaked_fds, "file descriptors left open :\n  " + "\n  ".join(map(_describe_fd, leaked_fds))


@pytest.fixture
def clock(leaks: Leaks) -> Iterator[ManualClock]:
    """The fake clock: time only moves with ``await clock.advance(seconds)``"""
    manual = ManualClock()
    yield manual
    assert manual.pending_timers == 0, f"{manual.pending_timers} timers still scheduled on the fake clock"


@pytest_asyncio.fixture
async def scope(clock: ManualClock, leaks: Leaks) -> AsyncIterator[TaskScope]:
    """A strict ``TaskScope`` on the fake clock

    Closed after the test: a task that failed is raised from here
    """
    task_scope = TaskScope('test', strict=True, clock=clock)
    leaks.track('scope', task_scope)
    yield task_scope
    await asyncio.wait_for(task_scope.close(timeout=1), timeout=5)


__all__ = [
    'Leaks',
    '_leak_guard',
    '_task_leak_check',
    'clock',
    'leaks',
    'pytest_runtest_setup',
    'pytest_runtest_teardown',
    'scope',
]
