"""Sending a request to the server and waiting for its answer"""

from __future__ import annotations

from collections.abc import Generator, Hashable
from contextlib import contextmanager
from typing import Protocol, TypeVar

from .._model.errors import NotConnectedError, RequestTimeoutError
from .._transport.errors import ConnectionLost
from .._transport.requests import NO_KEY, RequestRegistry
from ..protocol.primitives import MessageDataclass

__all__ = [
    'REQUEST_TIMEOUT',
    'ask',
    'not_connected',
    'to_not_connected',
]

R = TypeVar('R', bound=MessageDataclass)

REQUEST_TIMEOUT: float = 10.0
"""Seconds to wait for the answer of the server"""


class _Sender(Protocol):
    def send_nowait(self, *messages: MessageDataclass) -> None: ...


def to_not_connected(exc: ConnectionLost) -> NotConnectedError:
    """The public error for a connection to the server that was lost"""
    return NotConnectedError(f"not connected to the server ({exc.reason.value})")


@contextmanager
def not_connected() -> Generator[None]:
    """Give the public error for a lost connection to the server

    The connection errors stay internal for the code that retries or
    reconnects, a request made for a caller ends with ``NotConnectedError``

    :raise NotConnectedError: there is no connection to the server, or it was
        lost while the block waited for it
    """
    try:
        yield

    except ConnectionLost as exc:
        raise to_not_connected(exc) from exc


async def ask(
    link: _Sender,
    requests: RequestRegistry,
    reply_type: type[R],
    request: MessageDataclass,
    *,
    key: Hashable = NO_KEY,
    timeout: float = REQUEST_TIMEOUT,
) -> R:
    """Send ``request`` and return the reply of the server that has ``key``

    The wish for the reply is registered before the request is sent

    :raise RequestTimeoutError: no reply came within ``timeout`` seconds
    :raise NotConnectedError: there is no connection to the server, or it
        closed before the reply came. The server may have received the request
    """
    async with requests.expect(reply_type, key=key) as expectation:
        with not_connected():
            link.send_nowait(request)
            try:
                return await expectation.wait(timeout)

            except TimeoutError as exc:
                raise RequestTimeoutError(type(request).__qualname__.split('.')[0]) from exc
