"""Sending and asking messages of the protocol for the application"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Protocol, TypeVar

from .._model.errors import PeerError, RequestTimeoutError
from .._transport.connection import MessageConnection
from .._transport.errors import ConnectionLost
from .._transport.requests import PredicateError, RequestRegistry
from .._transport.router import Router
from ..protocol.codec import Channel
from ..protocol.primitives import MessageDataclass
from .ask import PeerPort, ServerPort, ask_peer, not_connected

__all__ = ['RawMessages']

R = TypeVar('R', bound=MessageDataclass)


class Peers(PeerPort, Protocol):
    async def send(self, username: str, *messages: MessageDataclass) -> None: ...


class RawMessages:
    """What ``client.raw`` does during a run

    :param observer: called with every message that came in, the kind of
        connection and the user that sent it, ``None`` for the server. It does
        not wait or raise
    """

    def __init__(
        self,
        link: ServerPort,
        peers: Peers,
        requests: RequestRegistry,
        router: Router,
        observer: Callable[[MessageDataclass, Channel, str | None], None],
    ) -> None:
        self._link: ServerPort = link
        self._peers: Peers = peers
        self._requests: RequestRegistry = requests
        self._observer: Callable[[MessageDataclass, Channel, str | None], None] = observer
        router.set_observer(self._seen)

    async def send_server(self, *messages: MessageDataclass) -> None:
        """
        :raise NotConnectedError: there is no connection to the server
        """
        with not_connected():
            await self._link.send(*messages)

    async def send_peer(self, username: str, *messages: MessageDataclass) -> None:
        """
        :raise PeerError: the user could not be reached, or the connection was
            lost
        """
        try:
            await self._peers.send(username, *messages)

        except ConnectionLost as exc:
            raise PeerError(f"the connection to {username} was lost") from exc

    async def request_server(
        self, message: MessageDataclass, expect: type[R], match: Callable[[R], bool] | None, timeout: float
    ) -> R:
        """Send a message and return the first one that matches after it

        :raise RequestTimeoutError: none came in time
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while waiting
        """
        with _errors_of_match(), not_connected():
            async with self._requests.expect(expect, where=match) as expectation:
                await self._link.send(message)
                try:
                    return await expectation.wait(timeout)

                except TimeoutError as exc:
                    raise RequestTimeoutError(type(message).__qualname__.partition('.')[0]) from exc

    async def request_peer(
        self,
        username: str,
        message: MessageDataclass,
        expect: type[R],
        match: Callable[[R], bool] | None,
        timeout: float,
    ) -> R:
        """Send a message to a user and return the first one of this user that
        matches after it

        :raise RequestTimeoutError: none came in time
        :raise PeerError: the user could not be reached, or the connection was
            lost while sending
        """
        with _errors_of_match():
            return await ask_peer(self._peers, self._requests, username, expect, message, where=match, timeout=timeout)

    def _seen(self, message: MessageDataclass, connection: MessageConnection) -> None:
        username = None if connection.kind is Channel.SERVER else connection.username
        self._observer(message, connection.kind, username)


@contextmanager
def _errors_of_match() -> Generator[None]:
    """Give what the application's own function raised as it is. Around what
    translates errors, which would take it for one of the connection
    """
    error: BaseException | None = None
    try:
        yield

    except PredicateError as exc:
        error = exc.error

    if error is not None:
        raise error
