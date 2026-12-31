"""Talking to the server: asking, sending and the error of a lost connection"""

from __future__ import annotations

from collections.abc import Callable, Generator, Hashable
from contextlib import AbstractContextManager, contextmanager
from typing import Protocol, TypeVar

from .._model.errors import NotConnectedError, PeerError, RequestTimeoutError
from .._transport.connection import MessageConnection
from .._transport.constants import SERVER_REQUEST_TIMEOUT
from .._transport.errors import ConnectionLost
from .._transport.requests import NO_KEY, RequestRegistry
from .._util.log import FieldLogger
from ..protocol.primitives import MessageDataclass

__all__ = [
    'REQUEST_TIMEOUT',
    'PeerPort',
    'PeerSender',
    'ServerPort',
    'ServerSender',
    'ask',
    'ask_peer',
    'not_connected',
    'send_if_connected',
    'to_not_connected',
]

logger = FieldLogger(__name__)

R = TypeVar('R', bound=MessageDataclass)

REQUEST_TIMEOUT: float = SERVER_REQUEST_TIMEOUT
"""Seconds to wait for the answer of the server"""


class ServerSender(Protocol):
    """Where messages for the server, or for a peer, are written"""

    def send_nowait(self, *messages: MessageDataclass) -> None: ...


class ServerPort(ServerSender, Protocol):
    """The connection to the server, which also answers questions"""

    async def send(self, *messages: MessageDataclass) -> None: ...
    async def request(
        self,
        message: MessageDataclass,
        reply_type: type[R],
        *,
        key: Hashable = NO_KEY,
        share: bool = False,
        timeout: float = REQUEST_TIMEOUT,
    ) -> R: ...


class PeerSender(Protocol):
    """Where messages for another user are written, it connects when needed"""

    async def send(self, username: str, *messages: MessageDataclass) -> None: ...


class PeerPort(Protocol):
    """The connections to other users"""

    async def get(self, username: str) -> MessageConnection: ...
    def busy(self, connection: MessageConnection) -> AbstractContextManager[None]: ...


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
    link: ServerPort,
    reply_type: type[R],
    message: MessageDataclass,
    *,
    key: Hashable = NO_KEY,
    share: bool = False,
    timeout: float = REQUEST_TIMEOUT,
) -> R:
    """Send ``message`` and return the reply of the server that has ``key``

    :param share: the callers that ask the same at the same time share one
        request, for reads only, see :class:`.ServerRequests`
    :raise RequestTimeoutError: no reply came within ``timeout`` seconds
    :raise NotConnectedError: there is no connection to the server, or it
        closed before the reply came. The server may have received the request
    """
    with not_connected():
        return await link.request(message, reply_type, key=key, share=share, timeout=timeout)


async def ask_peer(
    pool: PeerPort,
    requests: RequestRegistry,
    username: str,
    reply_type: type[R],
    message: MessageDataclass,
    *,
    key: Hashable = NO_KEY,
    where: Callable[[R], bool] | None = None,
    timeout: float,
) -> R:
    """Send ``message`` to a user and return the reply, which may come over
    another connection

    :param key: what identifies the reply, or ``where`` tells it
    :raise RequestTimeoutError: no reply came within ``timeout`` seconds
    :raise PeerError: the user could not be reached, or the connection was lost
        while sending
    :raise PredicateError: ``where`` raised
    """
    try:
        # Before the reply is expected: what comes while the connection is made
        # is not the answer to a question that was not sent
        connection = await pool.get(username)
        async with requests.expect(reply_type, peer=username, key=key, where=where) as expectation:
            with pool.busy(connection):
                await connection.send(message)

            return await expectation.wait(timeout)

    except TimeoutError as exc:
        raise RequestTimeoutError(type(message).__qualname__.partition('.')[0]) from exc

    except ConnectionLost as exc:
        # The connection to the user, not the one to the server
        raise PeerError(f"the connection to {username} was lost") from exc


def send_if_connected(sender: ServerSender, *messages: MessageDataclass, what: str) -> bool:
    """Write messages when the connection is there, for what nobody waits for

    :param what: what the messages are, for the log
    :return: whether the messages were written
    """
    if not messages:
        return True

    try:
        sender.send_nowait(*messages)

    except ConnectionLost:
        logger.debug("not sending %s : not connected", what)
        return False

    return True
