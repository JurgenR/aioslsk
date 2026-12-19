"""Keyed waiters: one implementation behind every "wait for what I expect"

A waiter is registered before the request is sent and removed in a
``finally``, by construction:

.. code-block:: python

    async with waiters.expect('alice') as waiter:
        link.send_nowait(request)
        reply = await waiter.wait(timeout=10)
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Hashable
from types import TracebackType
from typing import Any, Generic, Self, TypeVar

from .clock import Clock, SystemClock
from .tasks import dispatch_active

K = TypeVar('K', bound=Hashable)
V = TypeVar('V')


class HandlerAwaitError(RuntimeError):
    """A message handler waited for a reply

    The reader loop that runs the handler is what would deliver the reply, so
    the wait can only end by timing out. Raised in strict mode, which is how
    tests find the mistake
    """


class Expectation(Generic[K, V]):
    """A registered wish to be told about a key

    Use it as an async context manager. It can be used once: a timeout of
    :meth:`wait` ends the expectation, from then on :meth:`KeyedWaiters.resolve`
    skips it and a response that comes later is not consumed by it
    """

    def __init__(self, owner: KeyedWaiters[K, V], key: K) -> None:
        self._owner: KeyedWaiters[K, V] = owner
        self.key: K = key
        self._future: asyncio.Future[V] = asyncio.get_running_loop().create_future()
        self._registered: bool = False
        self._entered: bool = False
        self._expired: bool = False

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RuntimeError("an expectation can only be used once")

        # No await: the registration is complete before the caller can send
        self._entered = True
        self._owner._register(self)
        self._registered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._owner._unregister(self)
        self._registered = False
        if self._future.done() and not self._future.cancelled():
            # Retrieve it, so an unclaimed failure is not reported later
            self._future.exception()
        else:
            self._future.cancel()

    @property
    def done(self) -> bool:
        return self._future.done()

    def result(self) -> V:
        """The value that came in, without waiting

        For cleaning up after leaving the block: a value that arrived and was
        never taken may own something that has to be closed

        :raise asyncio.InvalidStateError: nothing came in
        :raise asyncio.CancelledError: the expectation ended without a value
        """
        return self._future.result()

    async def wait(self, timeout: float | None = None) -> V:
        """Wait for the value

        A value that came in before this call is returned at once

        :raise TimeoutError: nothing came within ``timeout`` seconds. The
            expectation is over, also when the caller catches this and
            stays in the ``async with`` block
        :raise BaseException: whatever the waiters were failed with
        :raise HandlerAwaitError: called from a message handler, in strict mode
        """
        if self._owner.strict and dispatch_active.get():
            raise HandlerAwaitError(f"a message handler cannot wait for {self.key!r}")

        if self._expired:
            raise TimeoutError(f"expectation for {self.key!r} has timed out")

        if not self._registered:
            raise RuntimeError("expectation is not registered: use an 'async with' block")

        # shield: a timeout of the waiter must not cancel the future that
        # resolve() may still set
        try:
            async with self._owner.clock.timeout(timeout):
                return await asyncio.shield(self._future)
        except TimeoutError:
            if not self._future.done():
                self._expired = True
                self._owner._unregister(self)
                self._registered = False
                self._future.cancel()
            raise


async def wait_first(
    *expectations: Expectation[Any, Any],
    timeout: float | None = None,
) -> tuple[Expectation[Any, Any], Any]:
    """Wait for whichever of the expectations is resolved first

    Both have to be registered. Nothing is cancelled: leaving their
    ``async with`` blocks removes them, as always

    :return: the expectation that was resolved, and its value
    :raise TimeoutError: none came within ``timeout`` seconds
    :raise BaseException: what the first one to finish was failed with
    :raise HandlerAwaitError: called from a message handler, in strict mode
    """
    if not expectations:
        raise ValueError("nothing to wait for")

    owner = expectations[0]._owner
    if owner.strict and dispatch_active.get():
        raise HandlerAwaitError("a message handler cannot wait for a reply")

    if any(not expectation._registered for expectation in expectations):
        raise RuntimeError("expectation is not registered: use an 'async with' block")

    futures = {expectation._future: expectation for expectation in expectations}
    async with owner.clock.timeout(timeout):
        done, _ = await asyncio.wait(futures, return_when=asyncio.FIRST_COMPLETED)

    future = next(future for future in futures if future in done)
    return futures[future], future.result()


class KeyedWaiters(Generic[K, V]):
    """Registry of expectations by key

    All the callers waiting for a key are woken by one :meth:`resolve`. In
    strict mode a wait from a message handler raises :class:`HandlerAwaitError`
    """

    def __init__(self, clock: Clock | None = None, *, strict: bool = False) -> None:
        self.clock: Clock = clock if clock is not None else SystemClock()
        self.strict: bool = strict
        self._waiters: defaultdict[K, list[Expectation[K, V]]] = defaultdict(list)

    def __len__(self) -> int:
        """Number of registered expectations"""
        return sum(len(waiters) for waiters in self._waiters.values())

    def __contains__(self, key: object) -> bool:
        return key in self._waiters

    def keys(self) -> list[K]:
        return list(self._waiters)

    def expect(self, key: K) -> Expectation[K, V]:
        """Create an expectation, registered on entering ``async with``"""
        return Expectation(self, key)

    def resolve(self, key: K, value: V) -> int:
        """Wake the waiters of ``key`` with ``value``

        Waiters that are already done (cancelled or timed out) are skipped

        :return: the number of waiters woken
        """
        woken = 0
        for waiter in list(self._waiters.get(key, ())):
            if not waiter._future.done():
                waiter._future.set_result(value)
                woken += 1
        return woken

    def fail(self, key: K, exc: BaseException) -> int:
        """Fail the waiters of ``key``: their ``wait()`` raises ``exc``"""
        failed = 0
        for waiter in list(self._waiters.get(key, ())):
            if not waiter._future.done():
                waiter._future.set_exception(exc)
                failed += 1
        return failed

    def fail_all(self, exc: BaseException) -> int:
        """Fail every waiter"""
        return sum(self.fail(key, exc) for key in list(self._waiters))

    def _register(self, expectation: Expectation[K, V]) -> None:
        self._waiters[expectation.key].append(expectation)

    def _unregister(self, expectation: Expectation[K, V]) -> None:
        waiters = self._waiters.get(expectation.key)
        if waiters is None:
            return

        try:
            waiters.remove(expectation)
        except ValueError:
            pass

        if not waiters:
            del self._waiters[expectation.key]
