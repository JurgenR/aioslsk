"""Asking the server something and waiting for its answer

One path for every question to the server: the wish for the reply is
registered, the request is sent and the reply is waited for, and a reply that
does not come in time is a :class:`.RequestTimeoutError`

Reads that several callers ask at the same time can share one request on the
wire. What is shared is identified by the server session (the generation), the
type of the reply and its key, so a request that was made in one session is
never joined by a caller of the next, and is not sent on the connection of the
next either
"""

from __future__ import annotations

from collections.abc import Hashable
from typing import Any, Protocol, TypeVar

from .._model.errors import RequestTimeoutError
from .._util.coalescer import Coalescer
from .._util.tasks import TaskScope
from ..protocol.primitives import MessageDataclass
from .constants import SERVER_REQUEST_TIMEOUT
from .errors import ConnectionLost
from .requests import NO_KEY, RequestRegistry
from .types import CloseReason

__all__ = [
    'ServerRequests',
]

R = TypeVar('R', bound=MessageDataclass)


class _Sender(Protocol):
    def send_nowait(self, *messages: MessageDataclass) -> None: ...


class ServerRequests:
    """Sends the requests of the application to the server

    :param link: where the requests are written
    :param requests: where the replies are matched, which knows the server
        session
    :param scope: where the requests that callers share are run
    """

    def __init__(self, link: _Sender, requests: RequestRegistry, scope: TaskScope) -> None:
        self._link: _Sender = link
        self._requests: RequestRegistry = requests
        self._shared: Coalescer[tuple[int, type[MessageDataclass], Hashable], Any] = Coalescer(scope)

    def __len__(self) -> int:
        """The requests that callers share and that are in flight"""
        return len(self._shared)

    async def request(
        self,
        message: MessageDataclass,
        reply_type: type[R],
        *,
        key: Hashable = NO_KEY,
        share: bool = False,
        timeout: float = SERVER_REQUEST_TIMEOUT,
    ) -> R:
        """Send ``message`` and return the reply of the server that has ``key``

        :param share: callers that ask for the same reply type and key in the
            same server session share one request. Only for reads, where the
            key says everything that the request asks and the answer is for
            everybody
        :param timeout: seconds to wait for the reply
        :raise RequestTimeoutError: no reply came within ``timeout`` seconds
        :raise ConnectionLost: there is no connection to the server, or it
            closed before the reply came. The server may have received the
            request
        """
        generation = self._requests.generation
        if not share:
            return await self._ask(generation, message, reply_type, key, timeout)

        reply = await self._shared.run(
            (generation, reply_type, key), lambda: self._ask(generation, message, reply_type, key, timeout)
        )
        assert isinstance(reply, reply_type)
        return reply

    async def _ask(
        self, generation: int, message: MessageDataclass, reply_type: type[R], key: Hashable, timeout: float
    ) -> R:
        if generation != self._requests.generation:
            # A shared request starts in a task, and the session may have
            # ended before it did: it does not go to the server of the next
            raise ConnectionLost(CloseReason.REQUESTED, "the server session ended before the request was sent")

        async with self._requests.expect(reply_type, key=key) as expectation:
            self._link.send_nowait(message)
            try:
                return await expectation.wait(timeout)

            except TimeoutError as exc:
                raise RequestTimeoutError(type(message).__qualname__.split('.')[0]) from exc
