"""Sending a request to the server and waiting for its answer"""

from __future__ import annotations

from collections.abc import Hashable
from typing import Protocol, TypeVar

from .._model.errors import RequestTimeoutError
from .._transport.requests import NO_KEY, RequestRegistry
from ..protocol.primitives import MessageDataclass

__all__ = [
    'REQUEST_TIMEOUT',
    'ask',
]

R = TypeVar('R', bound=MessageDataclass)

REQUEST_TIMEOUT: float = 10.0
"""Seconds to wait for the answer of the server"""


class _Sender(Protocol):
    def send_nowait(self, *messages: MessageDataclass) -> None: ...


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
    :raise ConnectionLost: the connection to the server closed first
    """
    async with requests.expect(reply_type, key=key) as expectation:
        link.send_nowait(request)
        try:
            return await expectation.wait(timeout)

        except TimeoutError as exc:
            raise RequestTimeoutError(type(request).__qualname__.split('.')[0]) from exc
