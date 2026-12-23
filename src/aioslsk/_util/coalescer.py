"""One request in flight per key, later callers join it"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Coroutine, Hashable
from dataclasses import dataclass
import logging
from typing import Any, Generic, TypeVar

from .tasks import TaskScope

__all__ = ['Coalescer']

logger = logging.getLogger(__name__)

K = TypeVar('K', bound=Hashable)
T = TypeVar('T')


@dataclass(frozen=True, slots=True)
class _Failed:
    """What a shared request raised, handed to every caller that joined it"""

    error: Exception


class Coalescer(Generic[K, T]):
    """Runs a request once for all the callers that ask for the same key

    The request runs in a task of the scope and not in the task of a caller:
    a caller that is cancelled stops waiting and the others keep their
    request. Nothing is kept once the request is done, the next call makes a
    new one

    An exception of the request is raised in every caller that joined it. It
    does not count as a failure of the task, so a strict scope does not
    report an expected error such as a timeout

    :param cancel_unused: stop a request when every caller of :meth:`run` left,
        for one that holds up others or that brings in a lot. Otherwise it goes
        on until it is done
    """

    def __init__(self, scope: TaskScope, *, cancel_unused: bool = False) -> None:
        self._scope: TaskScope = scope
        self._cancel_unused: bool = cancel_unused
        self._callers: Counter[asyncio.Task[T | _Failed]] = Counter()
        self._in_flight: dict[K, asyncio.Task[T | _Failed]] = {}

    def __len__(self) -> int:
        """Requests in flight, which is empty when idle"""
        return len(self._in_flight)

    def __contains__(self, key: object) -> bool:
        """A request for ``key`` is in flight"""
        return key in self._in_flight

    def start(self, key: K, make: Callable[[], Coroutine[Any, Any, T]]) -> asyncio.Task[T | _Failed]:
        """The request of ``key``, started when none is in flight

        Nothing waits for it, ``key`` is in flight when this returns. The task
        gives what :meth:`run` raises as its result

        :param make: creates the request, called only when none is in flight
        """
        task = self._in_flight.get(key)
        if task is None:
            task = self._scope.spawn(self._guard(make), name=f'request-{key!r}')
            self._in_flight[key] = task
            task.add_done_callback(lambda done: self._forget(key, done))

        return task

    async def run(self, key: K, make: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """Wait for the request of ``key``, starting it if none is in flight

        :param make: creates the request, called only when none is in flight
        """
        task = self.start(key, make)
        self._callers[task] += 1
        try:
            outcome = await asyncio.shield(task)

        finally:
            self._callers[task] -= 1
            if not self._callers[task]:
                del self._callers[task]
                if self._cancel_unused and not task.done():
                    # The next caller does not join what is being stopped
                    self._forget(key, task)
                    task.cancel()

        if isinstance(outcome, _Failed):
            raise outcome.error

        return outcome

    async def wait(self, key: K) -> Exception | None:
        """Wait until the request of ``key`` is done, if there is one

        A caller that only needs to know that the request ended, whatever
        came of it. The request is not touched when the caller is cancelled

        :return: what the request raised, ``None`` when there was no request,
            when it was cancelled and when it succeeded
        """
        task = self._in_flight.get(key)
        if task is None:
            return None

        await asyncio.wait([task])
        if task.cancelled():
            return None

        outcome = task.result()
        return outcome.error if isinstance(outcome, _Failed) else None

    def _forget(self, key: K, task: asyncio.Task[T | _Failed]) -> None:
        # A newer request for the key may have taken the place of this one
        if self._in_flight.get(key) is task:
            del self._in_flight[key]

    @staticmethod
    async def _guard(make: Callable[[], Coroutine[Any, Any, T]]) -> T | _Failed:
        # The request is created here and not by the caller, so there is no
        # coroutine that nobody awaits when the scope refuses the task
        try:
            return await make()
        except Exception as exc:
            return _Failed(exc)
