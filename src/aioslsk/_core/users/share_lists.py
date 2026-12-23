"""Asking a user for the list of everything that it shares"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Iterator
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass, field
from itertools import islice
import logging
from typing import Protocol

from ..._model.errors import PeerError, RequestTimeoutError
from ..._model.paths import REMOTE_SEPARATOR
from ..._model.shares import DirectoryListing, RemoteFile, SharesListing
from ..._transport.bodies import BodyExpectation, BodyReceiver
from ..._transport.connection import MessageConnection
from ..._transport.errors import ConnectionLost
from ..._transport.types import CloseReason
from ..._transport.requests import RequestRegistry
from ..._util.clock import Clock
from ..._util.tasks import run_uninterruptible
from ...protocol import messages as m
from ...protocol.errors import ProtocolError
from ...protocol.share_list import DirectoryPart, ShareListReader
from ..remote_files import remote_files

__all__ = ['ListingReceiver', 'PeerConnections', 'ShareLists']

logger = logging.getLogger(__name__)

BATCH: int = 4
"""Steps of the reader that are done in a thread at once, each is at most 256 KB
of the unpacked list
"""
REPLY_GRACE: float = 30
"""Seconds that a reply has to begin after the connection that the question was
sent on was lost. A client can answer over a new connection
"""


class PeerConnections(Protocol):
    async def get(self, username: str) -> MessageConnection: ...
    def connections(self, username: str) -> list[MessageConnection]: ...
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
        self._stopped: bool = False

    @property
    def listing(self) -> SharesListing:
        return SharesListing(self._username, tuple(self._directories), tuple(self._locked))

    async def receive(self, data: bytes) -> None:
        found = self._reader.feed(data)
        # A piece can unpack to hundreds of megabytes. In between others have
        # their turn in the threads, and it can be stopped
        while not self._stopped and await run_uninterruptible(None, self._read, found):
            pass

    def stop(self) -> None:
        self._stopped = True

    def complete(self) -> None:
        self._reader.end()

    def _read(self, found: Iterator[list[DirectoryPart]]) -> bool:
        """
        :return: whether there is more in this piece
        """
        steps = 0
        for parts in islice(found, BATCH):
            self._add(parts)
            steps += 1

        return steps == BATCH

    def _add(self, parts: list[DirectoryPart]) -> None:
        for part in parts:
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
    before its reply was complete the connections that the reply can still come
    in on are closed. It could be taken for the answer to the next question

    A client can answer over another connection than it was asked on. One that
    makes a new connection for an answer that nobody waits for any more cannot
    be told from one that answers the next question
    """

    def __init__(self, pool: PeerConnections, requests: RequestRegistry, clock: Clock) -> None:
        self._pool: PeerConnections = pool
        self._requests: RequestRegistry = requests
        self._clock: Clock = clock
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
        # Before the reply is expected: what comes while the connection is made
        # is not the answer to a question that was not sent
        connection = await self._pool.get(username)
        async with self._requests.expect_body(
            m.PeerSharesReply.Request, peer=username, receiver=receiver
        ) as expectation:
            try:
                with self._pool.busy(connection):
                    await connection.send(m.PeerSharesRequest.Request())

                async with self._clock.timeout(timeout):
                    await self._wait_begun(expectation, connection)
                    await expectation.wait()

            except BaseException:
                self._close(username, connection, expectation)
                raise

    async def _wait_begun(self, expectation: BodyExpectation, connection: MessageConnection) -> None:
        begun = expectation.begun
        await asyncio.wait([begun, connection.closed], return_when=asyncio.FIRST_COMPLETED)
        if begun.done() or connection.close_reason is CloseReason.TIMEOUT:
            # Closed because nothing was said for a while. A user that needs
            # long to make the list can still answer
            await begun
            return

        try:
            async with self._clock.timeout(REPLY_GRACE):
                await asyncio.wait([begun])

        except TimeoutError as exc:
            raise PeerError("the connection was closed before an answer came") from exc

    def _close(self, username: str, asked: MessageConnection, expectation: BodyExpectation) -> None:
        """Close what the rest of the reply, or all of it, can come in on"""
        connections = {asked, *self._pool.connections(username)}
        if expectation.connection is not None:
            connections.add(expectation.connection)

        for connection in connections:
            connection.abort()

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
