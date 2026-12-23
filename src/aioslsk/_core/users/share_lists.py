"""Asking a user for the list of everything that it shares"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass, field
import logging
from typing import Protocol

from ..._model.errors import PeerError, RequestTimeoutError
from ..._model.paths import REMOTE_SEPARATOR
from ..._model.shares import DirectoryListing, RemoteFile, SharesListing
from ..._transport.bodies import BodyReceiver
from ..._transport.connection import MessageConnection
from ..._transport.errors import ConnectionLost
from ..._transport.requests import RequestRegistry
from ..._util.tasks import run_uninterruptible
from ...protocol import messages as m
from ...protocol.errors import ProtocolError
from ...protocol.share_list import ShareListReader
from ..remote_files import remote_files

__all__ = ['ListingReceiver', 'PeerConnections', 'ShareLists']

logger = logging.getLogger(__name__)


class PeerConnections(Protocol):
    async def get(self, username: str) -> MessageConnection: ...
    def busy(self, connection: MessageConnection) -> AbstractContextManager[None]: ...


@dataclass(slots=True)
class _Turn:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class ListingReceiver:
    """Makes a :class:`.SharesListing` of a list while it comes in"""

    def __init__(self, username: str) -> None:
        self._username: str = username
        self._reader: ShareListReader = ShareListReader()
        self._directories: list[DirectoryListing] = []
        self._locked: list[DirectoryListing] = []
        self._files: list[RemoteFile] = []
        """Of the directory that is not complete yet"""

    @property
    def listing(self) -> SharesListing:
        return SharesListing(self._username, tuple(self._directories), tuple(self._locked))

    async def receive(self, data: bytes) -> None:
        await run_uninterruptible(None, self._read, data)

    def complete(self) -> None:
        self._reader.end()

    def _read(self, data: bytes) -> None:
        for part in self._reader.feed(data):
            # Some clients end it with a separator
            name = part.path.rstrip(REMOTE_SEPARATOR)
            files = remote_files(part.files(), name)
            if part.number or not part.last:
                self._files.extend(files)
                if not part.last:
                    continue

                files = tuple(self._files)
                self._files.clear()

            (self._locked if part.locked else self._directories).append(DirectoryListing(name, files))


class ShareLists:
    """Asks for lists of shares, one at a time from a user

    The reply does not say which question it answers. So the next question for
    the same user waits until the one before it is over, and when that ends
    before its reply was complete the connection is closed: what still comes is
    not taken for the answer to the next question
    """

    def __init__(self, pool: PeerConnections, requests: RequestRegistry) -> None:
        self._pool: PeerConnections = pool
        self._requests: RequestRegistry = requests
        self._turns: dict[str, _Turn] = {}

    async def browse(self, username: str, timeout: float) -> SharesListing:
        """The whole list

        :param timeout: seconds for all of it, from when the user was asked
        :raise PeerError: the user could not be reached, or what it sent is
            not a complete list
        :raise RequestTimeoutError: the list was not there in time
        """
        receiver = ListingReceiver(username)
        await self.receive(username, receiver, timeout)
        return receiver.listing

    async def receive(self, username: str, receiver: BodyReceiver, timeout: float) -> None:
        """Ask for the list and give it to ``receiver`` while it comes in,
        see :meth:`browse`
        """
        async with self._turn(username):
            try:
                await self._ask(username, receiver, timeout)

            except TimeoutError as exc:
                raise RequestTimeoutError('PeerSharesRequest') from exc

            except ConnectionLost as exc:
                raise PeerError(f"the connection to {username} was lost") from exc

            except ProtocolError as exc:
                raise PeerError(f"the list of shares of {username} cannot be read : {exc}") from exc

    async def _ask(self, username: str, receiver: BodyReceiver, timeout: float) -> None:
        async with self._requests.expect_body(
            m.PeerSharesReply.Request, peer=username, receiver=receiver
        ) as expectation:
            connection = await self._pool.get(username)
            try:
                with self._pool.busy(connection):
                    await connection.send(m.PeerSharesRequest.Request())

                await expectation.wait(timeout)

            except BaseException:
                # The user can answer over another one than it was asked on
                connection.abort()
                if expectation.connection is not None:
                    expectation.connection.abort()

                raise

    @asynccontextmanager
    async def _turn(self, username: str) -> AsyncGenerator[None]:
        turn = self._turns.setdefault(username, _Turn())
        turn.users += 1
        try:
            async with turn.lock:
                yield

        finally:
            turn.users -= 1
            if not turn.users:
                del self._turns[username]
