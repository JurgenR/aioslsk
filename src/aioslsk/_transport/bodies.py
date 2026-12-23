"""Handing on the body of a large message while it comes in

A list of shares can be hundreds of megabytes. The reader of the connection
gives it in pieces to whoever asked for it, so that it is never in memory as a
whole and what is there can be used before the rest came
"""

from __future__ import annotations

import asyncio
import logging
from types import TracebackType
from typing import TYPE_CHECKING, Protocol, Self

from .._util.clock import Clock
from ..protocol.errors import LimitExceededError
from ..protocol.primitives import MessageDataclass

if TYPE_CHECKING:
    from .connection import MessageConnection
    from .requests import RequestRegistry

__all__ = ['BodyExpectation', 'BodyReceiver', 'BodySink', 'Skip']

logger = logging.getLogger(__name__)


class BodyReceiver(Protocol):
    """What is done with the body of a reply"""

    def begin(self, size: int) -> None:
        """The body begins to come in, ``size`` bytes of it"""

    async def receive(self, data: bytes) -> None:
        """Take the next piece. The connection is not read while this runs,
        that is how a peer is kept from sending faster than we can take
        """

    def stop(self) -> None:
        """The reply is not wanted any more. Nothing is given after this, and
        :meth:`receive` returns as soon as it can when it is running
        """

    def complete(self) -> None:
        """All of the body came in

        :raise ProtocolError: it is not a whole message
        """


class BodySink(Protocol):
    """Where the reader of a connection writes a body"""

    async def write(self, data: bytes) -> None: ...
    def finish(self) -> None: ...
    def fail(self, exc: BaseException) -> None: ...


class Skip:
    """Takes a body that nobody asked for, or not any more"""

    async def write(self, data: bytes) -> None:
        pass

    def finish(self) -> None:
        pass

    def fail(self, exc: BaseException) -> None:
        pass


class BodyExpectation:
    """The wish for a reply that is taken in pieces, see
    :meth:`.RequestRegistry.expect_body`
    """

    def __init__(
        self,
        registry: RequestRegistry,
        clock: Clock,
        msg_type: type[MessageDataclass],
        peer: str,
        receiver: BodyReceiver,
    ) -> None:
        self.connection: MessageConnection | None = None
        """The connection that the reply comes in on, once it began"""
        self.peer: str = peer
        self.msg_type: type[MessageDataclass] = msg_type
        self._registry: RequestRegistry = registry
        self._clock: Clock = clock
        self._receiver: BodyReceiver = receiver
        self._done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._begun: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        """Done when the reply begins, or cannot come any more"""
        self._settled: asyncio.Event = asyncio.Event()
        """The receiver is not busy with a piece"""
        self._settled.set()

    async def __aenter__(self) -> Self:
        self._registry._add_body(self)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """When this returns the receiver is not used any more, whatever the
        block ended with: what belongs to it can be closed
        """
        self._registry._remove_body(self)
        if not self._done.done():
            self._done.cancel()

        elif not self._done.cancelled():
            self._done.exception()  # retrieved, also when nobody waited for it

        self._receiver.stop()
        cancelled = False
        while not self._settled.is_set():
            # The reader of the connection is in the receiver. Closing the
            # connection does not end that
            try:
                await self._settled.wait()

            except asyncio.CancelledError:
                cancelled = True

        if cancelled:
            raise asyncio.CancelledError

    async def wait_begun(self, timeout: float) -> None:
        """Wait until the reply begins to come in, :meth:`wait` tells when it
        never will

        :raise TimeoutError: it did not begin within ``timeout`` seconds
        """
        async with self._clock.timeout(timeout):
            await asyncio.shield(self._begun)

    async def wait(self, timeout: float | None = None) -> None:
        """Wait until all of the reply came in

        :raise TimeoutError: that took more than ``timeout`` seconds
        :raise ConnectionLost: the connection ended inside the reply
        :raise ProtocolError: the reply cannot be read
        """
        async with self._clock.timeout(timeout):
            await asyncio.shield(self._done)

    def begin(self, connection: MessageConnection, size: int) -> BodySink:
        """The reply begins. One that comes after it is skipped"""
        if self.connection is not None or self._done.done():
            return Skip()

        self.connection = connection
        self._receiver.begin(size)
        self._begun.set_result(None)
        return self

    async def write(self, data: bytes) -> None:
        """
        :raise LimitExceededError: nothing more is to be read from the peer
        """
        if self._done.done():
            # The rest of a body is skipped
            return

        self._settled.clear()
        try:
            await self._receiver.receive(data)

        except LimitExceededError as exc:
            self.fail(exc)
            raise

        except Exception as exc:
            self.fail(exc)

        finally:
            self._settled.set()

    def finish(self) -> None:
        if self._done.done():
            return

        try:
            self._receiver.complete()

        except Exception as exc:
            self.fail(exc)

        else:
            self._done.set_result(None)

    def fail(self, exc: BaseException) -> None:
        if not self._done.done():
            self._done.set_exception(exc)
            if not self._begun.done():
                self._begun.set_result(None)
