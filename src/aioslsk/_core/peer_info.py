"""What peers are told when they ask about us: what we share and who we are

Making a reply and sending it takes as long as it takes, so each one has a task
of its own. It goes back over the connection that the question came from
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
import logging
from typing import Protocol
from weakref import WeakKeyDictionary

from .._model.config import UserInfoConfig
from .._model.enums import UploadPermission
from .._model.errors import StoreError
from .._model.transfers import TransferStats
from .._transport.connection import MessageConnection
from .._transport.errors import ConnectionLost
from .._transport.router import Router
from .._util.config_view import ConfigView
from .._util.tasks import TaskScope
from ..protocol import messages as m
from .shares.replies import Reply

__all__ = ['PeerInfo']

logger = logging.getLogger(__name__)

MAX_WAITING: dict[str, int] = {'shares': 1, 'info': 1, 'directory': 1000}
"""Questions of one connection that wait for the reply to the one before. The
answer to the same question is the same, but every directory is another one
"""


class SharesReplies(Protocol):
    async def shares_reply(self, username: str) -> Reply | None: ...
    async def directory_reply(self, username: str, ticket: int, directory: str) -> Reply | None: ...


class Connections(Protocol):
    def busy(self, connection: MessageConnection) -> AbstractContextManager[None]: ...


class PeerInfo:
    """Answers peers that look at our shares

    :param shares: makes the replies, and decides who sees what
    :param info: what we say about ourselves
    :param stats: tells how busy the uploads are
    :param pool: owns the connections
    """

    def __init__(
        self,
        shares: SharesReplies,
        info: ConfigView[UserInfoConfig],
        stats: Callable[[], TransferStats],
        pool: Connections,
        scope: TaskScope,
    ) -> None:
        self._info: ConfigView[UserInfoConfig] = info
        self._stats: Callable[[], TransferStats] = stats
        self._shares: SharesReplies = shares
        self._pool: Connections = pool
        self._scope: TaskScope = scope
        self._waiting: WeakKeyDictionary[MessageConnection, Counter[str]] = WeakKeyDictionary()
        """The requests that wait for the one before them"""
        self._turns: WeakKeyDictionary[MessageConnection, asyncio.Lock] = WeakKeyDictionary()
        """Held while a question that came over the connection is answered"""

    def register_handlers(self, router: Router) -> None:
        router.register(m.PeerSharesRequest.Request, self._on_shares_request, owner='peer_info')
        router.register(m.PeerDirectoryContentsRequest.Request, self._on_directory_request, owner='peer_info')
        router.register(m.PeerUserInfoRequest.Request, self._on_info_request, owner='peer_info')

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

    def _on_info_request(self, message: m.PeerUserInfoRequest.Request, connection: MessageConnection) -> None:
        self._answer(connection, 'info', self._info_reply)

    async def _info_reply(self) -> Reply:
        info, stats = self._info(), self._stats()
        reply = m.PeerUserInfoReply.Request(
            description=info.description,
            has_picture=info.picture is not None,
            picture=info.picture,
            upload_slots=stats.upload_slots,
            queue_size=stats.queued_uploads,
            has_slots_free=stats.free_upload_slots > 0,
            # A file that we did not ask for is refused
            upload_permissions=UploadPermission.NO_ONE.value,
        )
        return Reply(reply.serialize(), lambda: True)

    def _answer(self, connection: MessageConnection, what: str, make: Callable[[], Awaitable[Reply | None]]) -> None:
        waiting = self._waiting.setdefault(connection, Counter())
        if waiting[what] >= MAX_WAITING[what]:
            logger.debug("ignored request from %s for %s : too many pending requests", connection.username, what)
            return

        if not self._scope.closing:
            waiting[what] += 1
            self._scope.spawn(self._reply(connection, what, make), name=f'reply-{what}-{connection.username}')

    async def _reply(
        self, connection: MessageConnection, what: str, make: Callable[[], Awaitable[Reply | None]]
    ) -> None:
        turn = self._turns.setdefault(connection, asyncio.Lock())
        # One at a time: a peer that asks a lot and reads slowly does not make
        # us keep all the replies
        with self._pool.busy(connection):
            try:
                await turn.acquire()

            finally:
                self._waiting[connection][what] -= 1

            try:
                try:
                    while connection.close_reason is None and (reply := await make()) is not None:
                        if await connection.send_serialized(reply.data, valid=reply.is_current):
                            return

                except ConnectionLost as exc:
                    logger.debug("failed to send reply to %s for %s : %s", connection.username, what, exc)

                except StoreError as exc:
                    logger.warning("failed to create reply to %s for %s", connection.username, what, exc_info=exc)

            finally:
                turn.release()
