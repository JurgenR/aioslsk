"""Task ownership

* :class:`TaskScope`: every task of the library is spawned in a scope that
  cancels it on close. This module is the only one that calls
  ``asyncio.create_task``, which is checked in CI
* :class:`Once`: an operation such as a shutdown that runs one time, for
  every caller that asks for it
* :func:`run_uninterruptible`: blocking work in a thread that a cancelled
  caller still waits for, so the lock it holds stays held until the thread
  is done
* :func:`run_to_completion`: the same for one short coroutine that makes
  something that would be lost if it was interrupted
* :func:`give_way`: for a thread that is busy with Python code
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import contextvars
from concurrent.futures import Executor
import io
import logging
import time
from typing import Any, TypeVar, TypeVarTuple

from . import thread_work
from .clock import Clock, SystemClock

logger = logging.getLogger(__name__)

T = TypeVar('T')
Ts = TypeVarTuple('Ts')

GIVE_WAY: float = 50e-6
"""Seconds that a busy thread sleeps to let the event loop go first"""

dispatch_active: contextvars.ContextVar[bool] = contextvars.ContextVar('aioslsk_dispatch_active', default=False)
"""Set by the router while a handler runs

:meth:`TaskScope.spawn` starts every task with it cleared, otherwise a task
spawned by a handler would inherit it
"""


class ScopeClosedError(RuntimeError):
    """A task was spawned in a scope that is closing or closed

    This is a bug in the caller: whatever spawns tasks has to be stopped
    before its scope closes
    """


def give_way() -> None:
    """Let the event loop run, for a thread that is busy with Python code

    The loop gives up the interpreter with every write to a socket. When a
    thread has it then, the loop waits 5 ms to get it back, and with many
    connections that adds up. So a thread that takes long calls this now and
    then. SQLite, zlib and the disk do not need it, they let go themselves
    """
    time.sleep(GIVE_WAY)


async def run_uninterruptible(executor: Executor | None, fn: Callable[[*Ts], T], *args: *Ts) -> T:
    """Run ``fn(*args)`` in a thread, also if the caller is cancelled

    If the caller is cancelled meanwhile it waits for ``fn`` anyway and then
    re-raises the cancellation

    A thread cannot be cancelled. With a plain ``await asyncio.to_thread(...)``
    a cancelled caller leaves at once and a lock around it is released while
    the thread is still moving the file. Here the lock is released only once
    the thread has finished. Keep ``fn`` short: one file operation or one
    transaction, as a cancellation waits for all of it

    If ``fn`` raised while the caller was being cancelled, nobody will see its
    exception, so it is logged
    """
    future = asyncio.get_running_loop().run_in_executor(executor, fn, *args)
    thread_work.track(future)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():  # also through repeated cancels
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                pass
            except BaseException:
                break

        if not future.cancelled() and (exc := future.exception()) is not None:
            logger.error(
                "uninterruptible %r failed while its caller was cancelled",
                fn,
                exc_info=exc,
            )

        raise  # the cancellation still wins


async def run_to_completion(coro: Coroutine[Any, Any, T], *, discard: Callable[[T], object] | None = None) -> T:
    """Run ``coro`` to its end, also if the caller is cancelled

    For one step that makes something and cannot be interrupted half way, such
    as binding a socket: a cancellation there leaves what was made with nobody
    to close it. If the caller is cancelled meanwhile it waits for ``coro`` and
    gives its result to ``discard``, then re-raises the cancellation. Keep
    ``coro`` short, a cancellation waits for all of it
    """
    task = asyncio.create_task(coro)
    task.add_done_callback(lambda task: task.cancelled() or task.exception())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():  # also through repeated cancels
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                pass
            except BaseException:
                break

        if discard is not None and not task.cancelled() and task.exception() is None:
            discard(task.result())

        raise


class TaskScope:
    """Owns tasks and cancels them when it is closed

    Not an ``asyncio.TaskGroup``: one failing task must not cancel its
    siblings, as 50 search replies are independent of each other. A failure
    is logged and, in strict mode, also collected and raised from
    :meth:`close`

    The contract:

    * :meth:`spawn` after :meth:`close` has started raises
      :class:`ScopeClosedError`
    * :meth:`close` is idempotent and concurrent callers wait for the same
      close
    * a task cannot close its own scope or one of its ancestors, it would
      wait for itself
    * tasks that are still running after the deadline are logged with their
      name and stack, and left. :attr:`unfinished_owning` tells which of them
      held a lock, a store job or an open file
    * a closed scope is not necessarily empty: a child scope stays attached
      to its parent until its last task has really finished, so a task is
      reachable through every ancestor for as long as it runs
    * every caller of :meth:`close` gets the same outcome
    """

    def __init__(
        self,
        name: str,
        *,
        strict: bool = False,
        clock: Clock | None = None,
        _parent: TaskScope | None = None,
    ) -> None:
        self.name: str = name
        self.strict: bool = strict
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._parent: TaskScope | None = _parent
        self._tasks: set[asyncio.Task[Any]] = set()
        self._owning: set[asyncio.Task[Any]] = set()
        self._children: list[TaskScope] = []
        self._failures: list[BaseException] = []
        self._closing: bool = False
        self._close_task: asyncio.Task[None] | None = None
        self._close_finished: bool = False
        self._close_failures: list[Exception] = []
        self._unfinished: list[asyncio.Task[Any]] = []

    def __repr__(self) -> str:
        return f"<TaskScope {self.name!r} tasks={len(self._tasks)} closing={self._closing}>"

    @property
    def closing(self) -> bool:
        return self._closing

    @property
    def clock(self) -> Clock:
        return self._clock

    def __len__(self) -> int:
        """Number of running tasks in this scope and its children"""
        return len(self._tasks) + sum(len(child) for child in self._children)

    @property
    def unfinished(self) -> list[asyncio.Task[Any]]:
        """Tasks that were still running when :meth:`close` gave up"""
        return [task for task in self._unfinished if not task.done()]

    @property
    def unfinished_owning(self) -> list[asyncio.Task[Any]]:
        """The :attr:`unfinished` tasks that were spawned as owning"""
        return [task for task in self.unfinished if self._is_owning(task)]

    def spawn(
        self,
        coro: Coroutine[Any, Any, T],
        *,
        name: str,
        owning: bool = False,
        on_failure: Callable[[BaseException | None], None] | None = None,
    ) -> asyncio.Task[T]:
        """Start a task in this scope

        :param owning: the task holds a transfer lock, a store job or an open
            file. After the close deadline the client must not tear down what
            it holds
        :param on_failure: makes the task *essential*: called with the
            exception when the task fails, or with ``None`` when it returns
            while the scope is still open. Not called when the task is
            cancelled. It is also called for a failure that comes while the
            scope is closing, as that is still a failure
        :raise ScopeClosedError: the scope is closing or closed
        """
        if self._closing:
            coro.close()  # not awaited: nothing to warn about
            raise ScopeClosedError(f"cannot spawn {name!r} : scope {self.name!r} is closing")

        # The task starts with the dispatch flag cleared
        context = contextvars.copy_context()
        context.run(dispatch_active.set, False)

        task = asyncio.create_task(coro, name=f'{self.name}/{name}', context=context)
        self._tasks.add(task)
        if owning:
            self._owning.add(task)

        task.add_done_callback(lambda done: self._on_done(done, on_failure))
        return task

    def child(self, name: str) -> TaskScope:
        """Create a scope that is closed together with this one

        It can also be closed on its own
        """
        if self._closing:
            raise ScopeClosedError(f"cannot create {name!r} : scope {self.name!r} is closing")

        scope = TaskScope(f'{self.name}/{name}', strict=self.strict, clock=self._clock, _parent=self)
        self._children.append(scope)
        return scope

    async def close(self, timeout: float) -> None:
        """Cancel the tasks of this scope and its children and wait for them

        Waits up to ``timeout`` seconds on the scope's clock

        :raise RuntimeError: called from one of the tasks being closed
        :raise ExceptionGroup: strict mode and tasks of the scope failed
        """
        # Also when another task started the close: waiting for it would be
        # waiting for itself
        current = asyncio.current_task()
        if current is not None and current in self._all_tasks():
            raise RuntimeError(f"a task cannot close its own scope : {self.name!r}")

        if self._close_task is None:
            self._mark_closing()
            self._close_task = asyncio.create_task(self._close(timeout), name=f'{self.name}/close')

        # shield: a caller that is cancelled stops waiting, the close goes on
        await asyncio.shield(self._close_task)

        if self._close_failures:
            raise ExceptionGroup(f"tasks of scope {self.name!r} failed", self._close_failures)

    # Internals

    def _is_owning(self, task: asyncio.Task[Any]) -> bool:
        return task in self._owning or any(child._is_owning(task) for child in self._children)

    def _all_tasks(self) -> set[asyncio.Task[Any]]:
        tasks = set(self._tasks)
        for child in self._children:
            tasks |= child._all_tasks()
        return tasks

    def _take_failures(self) -> list[BaseException]:
        """Take the failures that nobody has reported yet, here and below"""
        failures, self._failures = self._failures, []
        for child in self._children:
            failures += child._take_failures()
        return failures

    def _mark_closing(self) -> None:
        self._closing = True
        for child in self._children:
            child._mark_closing()
            # Closed by this scope, so there is no close of its own to wait for
            child._close_finished = True

    def _cancel_all(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for child in self._children:
            child._cancel_all()

    async def _close(self, timeout: float) -> None:
        self._cancel_all()
        tasks = self._all_tasks()
        pending: set[asyncio.Task[Any]] = tasks
        if tasks:
            try:
                async with self._clock.timeout(timeout):
                    _, pending = await asyncio.wait(tasks)
            except TimeoutError:
                pending = {task for task in tasks if not task.done()}

        self._unfinished = list(pending)
        for task in pending:
            logger.error(
                "task %s of scope %s did not finish within %s seconds, abandoning it : %s",
                task.get_name(),
                self.name,
                timeout,
                _stack_of(task),
            )

        # The outcome is fixed here, so every caller of close() sees the
        # same. Failures of the children are reported by the parent
        failures = self._take_failures()
        if self.strict:
            self._close_failures = [_as_exception(exc) for exc in failures]

        self._close_finished = True
        self._detach_if_finished()

    def _detach_if_finished(self) -> None:
        """Leave the parent once nothing is left to own

        Not before: the parent has to keep finding the tasks that outlived the
        deadline of this scope
        """
        if self._parent is None or not self._closing or not self._close_finished:
            return
        if self._tasks or self._children:
            return

        parent, self._parent = self._parent, None
        if self in parent._children:
            parent._children.remove(self)

        # Whatever failed after the close is for the parent to report
        parent._failures += self._failures
        self._failures = []
        parent._detach_if_finished()

    def _on_done(self, task: asyncio.Task[Any], on_failure: Callable[[BaseException | None], None] | None) -> None:
        self._tasks.discard(task)
        self._owning.discard(task)
        try:
            self._report(task, on_failure)
        finally:
            self._detach_if_finished()

    def _report(self, task: asyncio.Task[Any], on_failure: Callable[[BaseException | None], None] | None) -> None:
        if task.cancelled():
            return

        exc = task.exception()
        if exc is not None:
            logger.error("task %s failed", task.get_name(), exc_info=exc)
            if self.strict:
                self._failures.append(exc)
        elif on_failure is not None and not self._closing:
            logger.error("essential task %s returned while its scope %s is open", task.get_name(), self.name)
            if self.strict:
                self._failures.append(EssentialTaskExitedError(f"essential task {task.get_name()!r} returned"))
        else:
            return

        if on_failure is not None:
            try:
                on_failure(exc)
            except Exception as handler_exc:
                logger.exception("failure handler of task %s raised", task.get_name())
                if self.strict:
                    self._failures.append(handler_exc)


class Once:
    """Runs an operation one time, whoever asks and however often

    Every caller waits for the same run and gets its outcome, an exception
    included. The run is a task of its own: a caller that is cancelled stops
    waiting and the run goes on, so a later caller does not start over and is
    not left with something that was half done

    :param operation: the coroutine function to run
    :param name: the name of the task
    """

    def __init__(self, operation: Callable[[], Coroutine[Any, Any, None]], *, name: str) -> None:
        self._operation: Callable[[], Coroutine[Any, Any, None]] = operation
        self._name: str = name
        self._task: asyncio.Task[None] | None = None

    @property
    def started(self) -> bool:
        """Whether the operation was asked for, it may still be running"""
        return self._task is not None

    @property
    def done(self) -> bool:
        return self._task is not None and self._task.done()

    def start(self) -> None:
        """Start the operation if nobody did, without waiting for it"""
        if self._task is None:
            self._task = asyncio.create_task(self._operation(), name=self._name)
            # Retrieved here, so that a run nobody waits for any more does not
            # report its exception as one that was never retrieved
            self._task.add_done_callback(lambda task: task.cancelled() or task.exception())

    async def run(self) -> None:
        """Start the operation if nobody did and wait until it is over"""
        self.start()
        assert self._task is not None
        await asyncio.shield(self._task)


class EssentialTaskExitedError(RuntimeError):
    """An essential task returned while its scope was still open"""


def _as_exception(exc: BaseException) -> Exception:
    return exc if isinstance(exc, Exception) else RuntimeError(repr(exc))


def _stack_of(task: asyncio.Task[Any]) -> str:
    buffer = io.StringIO()
    task.print_stack(file=buffer)
    return buffer.getvalue()
