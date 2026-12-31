"""The connections to peers that carry messages (``P``)"""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial

from .._model.errors import PeerError
from .._util.log import FieldLogger
from .._util.tasks import ScopeClosedError, TaskScope
from ..protocol.primitives import MessageDataclass
from .capacity import max_connections
from .connection import MessageConnection
from .connector import IncomingPeer, PeerConnector
from .constants import MAX_PEER_CONNECTIONS, MAX_POOL_CONNECTIONS
from .errors import ConnectionLost
from .requests import RequestRegistry
from .router import Router
from .types import CloseReason, PeerKind

__all__ = ['PeerPool']

logger = FieldLogger(__name__)


@dataclass(slots=True)
class _State:
    """What the pool knows about one of its connections"""

    connection: MessageConnection
    opened_by_peer: bool
    busy: int = 0
    """Work that uses the connection and that the reader loop does not see"""


class PeerPool:
    """Reuses connections to peers and runs their reader loops

    * Concurrent callers that want a connection to the same user share one
      connect. It runs in a task of the pool and ends by its own timeout, and a
      caller that gives up does not stop it for the others
    * Several established connections to a user are fine, only the attempts to
      make one are shared
    * A connection on which nothing is sent or received is closed early, such as
      the second one of a race, unless a reply of the user is expected: it may
      come over that connection
    * A connection that the peer opened is closed when it is no longer needed,
      see :meth:`close_if_idle`. The others close on the idle timeout
    """

    def __init__(
        self,
        connector: PeerConnector,
        router: Router,
        requests: RequestRegistry,
        scope: TaskScope,
    ) -> None:
        self._connector: PeerConnector = connector
        self._router: Router = router
        self._requests: RequestRegistry = requests
        self._scope: TaskScope = scope
        self._states: dict[MessageConnection, _State] = {}
        self._by_user: dict[str, list[MessageConnection]] = {}
        self._connecting: dict[str, asyncio.Task[MessageConnection | PeerError]] = {}
        self._closing: bool = False

    def __len__(self) -> int:
        """Connections and connects in progress, which is empty when idle"""
        return len(self._states) + len(self._connecting)

    @property
    def limit(self) -> int:
        """The connections that there can be, which depends on the system"""
        return max_connections(MAX_POOL_CONNECTIONS)

    def connections(self, username: str) -> list[MessageConnection]:
        """The open connections to a user"""
        return [c for c in self._by_user.get(username, ()) if not c.closed.done()]

    async def get(self, username: str) -> MessageConnection:
        """An established connection to a user, made if there is none

        :raise PeerError: the user could not be reached, or the pool is closed
        """
        if self._closing:
            raise PeerError("the pool is closed")

        for connection in self._by_user.get(username, ()):
            if not connection.closed.done():
                return connection

        task = self._connecting.get(username)
        if task is None:
            if len(self) >= self.limit:
                raise PeerError(f"{len(self)} connections are open or being made")

            task = self._scope.spawn(self._connect(username), name=f'connect-{username}')
            self._connecting[username] = task
            task.add_done_callback(lambda _: self._connecting.pop(username, None))

        # Does not cancel the task when this caller is cancelled, and raises
        # only for this caller: the pool may be stopping the connect meanwhile
        await asyncio.wait([task])
        if task.cancelled():
            raise PeerError("the pool is closed")

        result = task.result()
        if isinstance(result, PeerError):
            raise result
        return result

    async def send(self, username: str, *messages: MessageDataclass) -> None:
        """Send to a user over a connection that is there or made for it

        :raise PeerError: the user could not be reached
        :raise ConnectionLost: sending failed
        """
        connection = await self.get(username)
        with self.busy(connection):
            await connection.send(*messages)

    def adopt(self, incoming: IncomingPeer) -> None:
        """Take over a connection that a peer made, the acceptor of ``P``"""
        if incoming.kind is not PeerKind.PEER or not isinstance(incoming.connection, MessageConnection):
            raise ValueError("the pool only takes peer connections")

        connection = incoming.connection
        if self._closing:
            connection.abort()
            return

        open_ones = self.connections(incoming.username)
        if len(open_ones) >= MAX_PEER_CONNECTIONS:
            logger.debug("%s connection limit for this user reached (%d), closing", connection, len(open_ones))
            connection.abort(CloseReason.OVERLOADED)
            return

        if len(self._states) >= self.limit:
            logger.warning("%s connection limit reached (%d), closing", connection, len(self._states))
            connection.abort(CloseReason.OVERLOADED)
            return

        self._register(connection, opened_by_peer=True)

    @contextmanager
    def busy(self, connection: MessageConnection) -> Generator[None]:
        """Mark work that uses a connection, so it is not closed under it"""
        state = self._states.get(connection)
        if state is None:
            yield
            return

        state.busy += 1
        try:
            yield
        finally:
            state.busy -= 1

    def close_if_idle(self, connection: MessageConnection) -> bool:
        """Close a connection that the peer opened and that nothing needs

        Nothing needs it when no request to the peer is waiting for a reply,
        no work marked with :meth:`busy` uses it and nothing is left to be
        sent. The caller is usually the handler of a message that ends the
        exchange, so what the reader loop is running is not counted

        :return: whether it is being closed
        """
        state = self._states.get(connection)
        if state is None or not state.opened_by_peer or self._needed(connection) or connection.buffered:
            return False

        # At once, so that nobody gets it from the pool from here on. Nothing is
        # buffered, so nothing is lost. The reader loop finishes the close
        connection.abort()
        return True

    async def close(self) -> None:
        """Stop the connects that are running and close every connection

        Nothing is registered once this has been called: a connection that
        arrives later is closed
        """
        self._closing = True

        connecting = list(self._connecting.values())
        for task in connecting:
            task.cancel()
        if connecting:
            await asyncio.wait(connecting)

        connections = list(self._states)
        for connection in connections:
            connection.abort()
        await asyncio.gather(*[connection.close() for connection in connections])

    async def _connect(self, username: str) -> MessageConnection | PeerError:
        try:
            connection = await self._connector.connect(username, PeerKind.PEER)
        except PeerError as exc:
            return exc

        if not isinstance(connection, MessageConnection):
            raise TypeError("the connector returned a file connection for a peer connection")

        if self._closing:
            connection.abort()
            return PeerError("the pool is closed")
        if len(self._states) >= self.limit:
            connection.abort(CloseReason.OVERLOADED)
            return PeerError(f"{len(self._states)} connections are open")

        if not self._register(connection, opened_by_peer=False):
            return PeerError("the pool is closed")

        return connection

    def _register(self, connection: MessageConnection, *, opened_by_peer: bool) -> bool:
        """Keep the connection and read from it, ``False`` if the scope ends"""
        username = connection.username
        if username is None:
            raise ValueError("a peer connection has a username")

        try:
            self._scope.spawn(self._read(connection), name=f'peer-reader-{username}')
        except ScopeClosedError:
            connection.abort()
            return False

        connection.body_sink = partial(self._requests.body_sink, connection)
        connection.needed = partial(self._needed, connection)
        self._states[connection] = _State(connection, opened_by_peer)
        self._by_user.setdefault(username, []).append(connection)
        return True

    def _needed(self, connection: MessageConnection) -> bool:
        """Whether work uses the connection or a reply of the user may come"""
        state = self._states.get(connection)
        if state is not None and state.busy:
            return True

        return connection.username is not None and self._requests.pending_for_peer(connection.username) > 0

    async def _read(self, connection: MessageConnection) -> None:
        try:
            async for message in connection.messages():
                await self._router.dispatch(message, connection)
        except ConnectionLost as exc:
            logger.debug("%s %s", connection, exc)
        finally:
            await connection.close(
                CloseReason.REQUESTED if connection.close_reason is None else connection.close_reason
            )
            self._forget(connection)

    def _forget(self, connection: MessageConnection) -> None:
        self._states.pop(connection, None)
        username = connection.username
        if username is None:
            return

        connections = self._by_user.get(username)
        if connections is not None:
            if connection in connections:
                connections.remove(connection)
            if not connections:
                del self._by_user[username]
