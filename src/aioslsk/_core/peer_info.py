"""What peers are told when they ask about us: what we share

Making a reply and sending it takes as long as it takes, so each one has a task
of its own. It goes back over the connection that the question came from
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
import logging
from typing import Protocol
from weakref import WeakKeyDictionary

from .._model.errors import StoreError
from .._transport.connection import MessageConnection
from .._transport.errors import ConnectionLost
from .._transport.router import Router
from .._util.tasks import TaskScope
from ..protocol import messages as m
from .shares.replies import Reply

__all__ = ['PeerInfo']

logger = logging.getLogger(__name__)


class SharesReplies(Protocol):
    async def shares_reply(self, username: str) -> Reply | None: ...
    async def directory_reply(self, username: str, ticket: int, directory: str) -> Reply | None: ...


class Connections(Protocol):
    def busy(self, connection: MessageConnection) -> AbstractContextManager[None]: ...


class PeerInfo:
    """Answers peers that look at our shares

    :param shares: makes the replies, and decides who sees what
    :param pool: owns the connections
    """

    def __init__(self, shares: SharesReplies, pool: Connections, scope: TaskScope) -> None:
        self._shares: SharesReplies = shares
        self._pool: Connections = pool
        self._scope: TaskScope = scope
        self._turns: WeakKeyDictionary[MessageConnection, asyncio.Lock] = WeakKeyDictionary()
        """Held while a question that came over the connection is answered"""

    def register_handlers(self, router: Router) -> None:
        router.register(m.PeerSharesRequest.Request, self._on_shares_request, owner='peer_info')
        router.register(m.PeerDirectoryContentsRequest.Request, self._on_directory_request, owner='peer_info')

    def _on_shares_request(self, message: m.PeerSharesRequest.Request, connection: MessageConnection) -> None:
        username = connection.username
        if username is not None:
            self._answer(connection, 'shares', lambda: self._shares.shares_reply(username))

    def _on_directory_request(
        self, message: m.PeerDirectoryContentsRequest.Request, connection: MessageConnection
    ) -> None:
        username = connection.username
        if username is not None:
            self._answer(
                connection,
                'directory',
                lambda: self._shares.directory_reply(username, message.ticket, message.directory),
            )

    def _answer(self, connection: MessageConnection, what: str, make: Callable[[], Awaitable[Reply | None]]) -> None:
        if not self._scope.closing:
            self._scope.spawn(self._reply(connection, what, make), name=f'reply-{what}-{connection.username}')

    async def _reply(
        self, connection: MessageConnection, what: str, make: Callable[[], Awaitable[Reply | None]]
    ) -> None:
        turn = self._turns.setdefault(connection, asyncio.Lock())
        # One at a time: a peer that asks a lot and reads slowly does not make
        # us keep all the replies
        with self._pool.busy(connection):
            async with turn:
                try:
                    while connection.close_reason is None and (reply := await make()) is not None:
                        if await connection.send_serialized(reply.data, valid=reply.is_current):
                            return

                except ConnectionLost as exc:
                    logger.debug("%s did not get the reply about the %s : %s", connection.username, what, exc)

                except StoreError as exc:
                    logger.warning("cannot tell %s about the %s", connection.username, what, exc_info=exc)
