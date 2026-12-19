"""Timers and periodic tasks on the controllable clock

Both run their coroutines in a :class:`.TaskScope`, so they are cancelled
when the scope closes, and wait on the :class:`.Clock`, so a test can
advance them
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import logging
from typing import Any

from .clock import Clock
from .tasks import TaskScope

logger = logging.getLogger(__name__)

Interval = float | Callable[[], float]
"""A number of seconds, or a function that returns it

The function is called each time the task waits, so a changed setting takes
effect at the next round
"""


class Timer:
    """Runs a coroutine function once after a delay

    The wait is a task of the scope, so closing the scope also ends a timer
    that has not fired yet. It can be started again, or moved with
    :meth:`reschedule`. Both can be done from the callback itself

    The callbacks of one timer never overlap: when the callback moves its own
    timer, the next round waits for the running callback to finish before it
    calls it again. Starting a timer of a scope that is closing does nothing
    """

    def __init__(
        self,
        scope: TaskScope,
        delay: float,
        callback: Callable[[], Coroutine[Any, Any, None]],
        *,
        name: str = 'timer',
    ) -> None:
        self._scope: TaskScope = scope
        self._clock: Clock = scope.clock
        self.delay: float = delay
        self._callback: Callable[[], Coroutine[Any, Any, None]] = callback
        self._name: str = name
        self._task: asyncio.Task[None] | None = None
        self._waiting: bool = False
        self._running: asyncio.Task[None] | None = None

    @property
    def active(self) -> bool:
        """Whether the timer is waiting or its callback is still running"""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the timer, does nothing if it is already waiting"""
        if self._waiting or self._scope.closing:
            return

        self._waiting = True
        self._task = self._scope.spawn(self._run(self.delay), name=self._name)

    def cancel(self) -> None:
        """Stop the timer and cancel the callback if it is running

        A callback that cancels its own timer is left to finish
        """
        current = asyncio.current_task()
        for task in (self._task, self._running):
            if task is not None and task is not current:
                task.cancel()

        self._task = None
        self._waiting = False

    def reschedule(self, delay: float | None = None) -> None:
        """Restart the wait, with a new delay if one is given"""
        if delay is not None:
            self.delay = delay

        self.cancel()
        self.start()

    async def _run(self, delay: float) -> None:
        previous = self._running
        try:
            await self._clock.sleep(delay)
            self._waiting = False

            # Not at the same time as the callback of an earlier round
            while previous is not None and not previous.done():
                await asyncio.wait([previous])

            current = asyncio.current_task()
            self._running = current
            try:
                await self._callback()
            finally:
                if self._running is current:
                    self._running = None
        finally:
            if self._task is asyncio.current_task():
                self._waiting = False


class BackgroundTask:
    """Runs a coroutine function over and over, waiting between runs

    An exception of the job is logged and the task goes on with the next
    round: a periodic job that dies silently is worse than one that fails
    once. In a strict scope the exception ends the task instead, so that
    tests see it

    :param job: the coroutine function, it may return the number of seconds
        to wait before the next run instead of the interval
    :param preempt_wait: wait one interval before the first run
    """

    def __init__(
        self,
        scope: TaskScope,
        interval: Interval,
        job: Callable[[], Coroutine[Any, Any, float | None]],
        *,
        name: str = 'background-task',
        preempt_wait: bool = False,
    ) -> None:
        self._scope: TaskScope = scope
        self._clock: Clock = scope.clock
        self.interval: Interval = interval
        self.preempt_wait: bool = preempt_wait
        self.name: str = name
        self._job: Callable[[], Coroutine[Any, Any, float | None]] = job
        self._task: asyncio.Task[None] | None = None
        self._stopping: asyncio.Task[None] | None = None

    def resolve_interval(self) -> float:
        if isinstance(self.interval, (int, float)):
            return self.interval

        return self.interval()

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the task, does nothing if it is running

        A task that was cancelled and is still cleaning up is waited for
        before the new one runs its first round
        """
        if not self.is_running():
            logger.debug("starting task : %s", self.name)
            self._task = self._scope.spawn(self._run(self._stopping), name=self.name)
            self._stopping = None

    def cancel(self) -> asyncio.Task[None] | None:
        """Cancel the task, returns it so the caller can wait for it"""
        task, self._task = self._task, None
        if task is not None:
            logger.debug("cancelling task : %s", self.name)
            task.cancel()
            self._stopping = task
        return task

    async def _run(self, previous: asyncio.Task[None] | None = None) -> None:
        while previous is not None and not previous.done():
            await asyncio.wait([previous])

        if self.preempt_wait:
            await self._clock.sleep(self.resolve_interval())

        while True:
            next_interval = None
            try:
                next_interval = await self._job()
            except Exception:
                logger.exception("job of task %s failed", self.name)
                if self._scope.strict:
                    raise

            if next_interval is None:
                next_interval = self.resolve_interval()
            await self._clock.sleep(next_interval)
