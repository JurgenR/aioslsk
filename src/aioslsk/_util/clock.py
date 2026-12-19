"""The controllable clock

Every timer, sleep and timeout in the library goes through a :class:`Clock`,
so a test can swap the :class:`SystemClock` for a :class:`ManualClock` and
advance time instead of sleeping. Library code outside ``_util`` never calls
``asyncio.sleep``, ``asyncio.timeout``, ``loop.call_later`` or
``time.monotonic()`` directly
"""

from __future__ import annotations

import abc
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
import heapq
import itertools
import logging
import time
from types import TracebackType
from typing import Any, Protocol, Self, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar('T')


class TimerHandle(Protocol):
    """A scheduled callback that can still be cancelled"""

    def cancel(self) -> None: ...

    def cancelled(self) -> bool: ...


class Clock(abc.ABC):
    """Source of time for everything that waits"""

    @abc.abstractmethod
    def monotonic(self) -> float:
        """Seconds on a clock that only goes forward, for deadlines"""

    @abc.abstractmethod
    def time(self) -> float:
        """Seconds since the epoch, for timestamps that are stored or shown"""

    @abc.abstractmethod
    async def sleep(self, delay: float) -> None:
        """Suspend for ``delay`` seconds

        A ``delay`` of 0 or less only yields to the loop
        """

    @abc.abstractmethod
    def call_later(self, delay: float, callback: Callable[..., object], *args: Any) -> TimerHandle:
        """Call ``callback(*args)`` after ``delay`` seconds

        The callback is synchronous and runs on the loop
        """

    def timeout(self, delay: float | None) -> AbstractAsyncContextManager[Any]:
        """Async context manager that times out the block

        Raises :class:`TimeoutError` from the block once ``delay`` seconds
        have passed on this clock, ``None`` means no timeout. Like
        ``asyncio.timeout`` but on this clock
        """
        return Timeout(self, delay)

    async def wait_for(self, awaitable: Awaitable[T], timeout: float | None) -> T:
        """``asyncio.wait_for`` on this clock"""
        async with self.timeout(timeout):
            return await awaitable


class SystemClock(Clock):
    """The real clock: the event loop's timers and ``time.monotonic()``"""

    def monotonic(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        return time.time()

    async def sleep(self, delay: float) -> None:
        await asyncio.sleep(max(delay, 0))

    def call_later(self, delay: float, callback: Callable[..., object], *args: Any) -> TimerHandle:
        return asyncio.get_running_loop().call_later(max(delay, 0), callback, *args)

    def timeout(self, delay: float | None) -> AbstractAsyncContextManager[Any]:
        # The loop's own machinery, so the library keeps no cancellation
        # code of its own for the real clock
        return asyncio.timeout(delay)


class Timeout:
    """Implements :meth:`Clock.timeout`

    A timeout cancels the task that is inside the block and turns that
    cancellation into a ``TimeoutError`` on the way out, unless something else
    also cancelled the task: then the cancellation wins
    """

    def __init__(self, clock: Clock, delay: float | None) -> None:
        self._clock: Clock = clock
        self._delay: float | None = delay
        self._task: asyncio.Task[Any] | None = None
        self._handle: TimerHandle | None = None
        self._cancelling_on_enter: int = 0
        self._expired: bool = False

    @property
    def expired(self) -> bool:
        return self._expired

    async def __aenter__(self) -> Self:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Timeout should be used inside a task")

        self._task = task
        self._cancelling_on_enter = task.cancelling()
        if self._delay is not None:
            self._handle = self._clock.call_later(self._delay, self._on_expired)
        return self

    def _on_expired(self) -> None:
        if self._task is not None:
            self._expired = True
            self._task.cancel()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

        if self._expired and self._task is not None:
            if self._task.uncancel() <= self._cancelling_on_enter and exc_type is asyncio.CancelledError:
                raise TimeoutError from exc


class _ManualHandle:
    __slots__ = ('_cancelled', 'args', 'callback', 'when')

    def __init__(self, when: float, callback: Callable[..., object], args: tuple[Any, ...]) -> None:
        self.when: float = when
        self.callback: Callable[..., object] = callback
        self.args: tuple[Any, ...] = args
        self._cancelled: bool = False

    def cancel(self) -> None:
        self._cancelled = True

    def cancelled(self) -> bool:
        return self._cancelled


class ManualClock(Clock):
    """A clock that only moves when the test says so

    Time starts at 0 (``time()`` at ``start_time``) and moves with
    :meth:`advance`, which fires the timers that are due in order and lets the
    tasks they wake run before the next one fires. Nothing sleeps for real

    .. code-block:: python

        task = asyncio.create_task(clock.sleep(60))
        await clock.advance(59)
        assert not task.done()
        await clock.advance(1)
        assert task.done()
    """

    def __init__(self, start_time: float = 1_700_000_000.0, settle_rounds: int = 25) -> None:
        self._now: float = 0.0
        self._start_time: float = start_time
        self.settle_rounds: int = settle_rounds
        """How many times :meth:`settle` yields to the loop

        Raise it for code with long chains of tasks waking each other, lower
        it for a test that fires many timers
        """
        self._heap: list[tuple[float, int, _ManualHandle]] = []
        self._counter = itertools.count()

    def monotonic(self) -> float:
        return self._now

    def time(self) -> float:
        return self._start_time + self._now

    def call_later(self, delay: float, callback: Callable[..., object], *args: Any) -> TimerHandle:
        handle = _ManualHandle(self._now + max(delay, 0), callback, args)
        heapq.heappush(self._heap, (handle.when, next(self._counter), handle))
        return handle

    async def sleep(self, delay: float) -> None:
        if delay <= 0:
            await asyncio.sleep(0)
            return

        future = asyncio.get_running_loop().create_future()
        handle = self.call_later(delay, _resolve, future)
        try:
            await future
        finally:
            handle.cancel()

    @property
    def pending_timers(self) -> int:
        """Number of timers and sleeps that have not fired or been cancelled"""
        return sum(1 for _, _, handle in self._heap if not handle.cancelled())

    def next_deadline(self) -> float | None:
        """When the next timer is due, ``None`` if there is none"""
        for when, _, handle in sorted(self._heap):
            if not handle.cancelled():
                return when
        return None

    async def settle(self) -> None:
        """Let everything that is ready to run on the loop run

        Time does not move. This gives the tasks a fixed number of turns
        (:attr:`settle_rounds`), it does not wait until nothing is runnable:
        a test must not depend on how many turns a chain of tasks takes
        """
        for _ in range(self.settle_rounds):
            await asyncio.sleep(0)

    async def advance(self, delta: float) -> None:
        """Move time forward by ``delta`` seconds

        Every timer that comes due on the way is fired, in order. Timers that
        are scheduled by the ones that fire are fired too if they fall inside
        the interval
        """
        if delta < 0:
            raise ValueError("cannot move the clock backwards")

        target = self._now + delta
        await self.settle()
        while self._heap and self._heap[0][0] <= target:
            _, _, handle = heapq.heappop(self._heap)
            if handle.cancelled():
                continue

            self._now = max(self._now, handle.when)
            handle.callback(*handle.args)
            await self.settle()

        self._now = target
        await self.settle()

    async def advance_to_next(self) -> bool:
        """Move time to the next timer and fire it

        :return: False if there is no timer
        """
        deadline = self.next_deadline()
        if deadline is None:
            return False

        await self.advance(max(deadline - self._now, 0))
        return True


def _resolve(future: asyncio.Future[Any]) -> None:
    if not future.done():
        future.set_result(None)
