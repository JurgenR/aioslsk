"""Getting connections to peers, in all four ways

======================  ===========================  ========================
path                    trigger                      handed to
======================  ===========================  ========================
direct, outgoing        we connect, send ``PeerInit``  the caller of connect()
indirect, outgoing      we send ``ConnectToPeer``, the  the caller of connect()
                        peer connects to us and sends
                        ``PierceFirewall(ticket)``
direct, incoming        the peer connects to us and    the acceptor of its kind
                        sends ``PeerInit``
indirect, incoming      the server sends               the acceptor of its kind
                        ``ConnectToPeer``, we connect
                        and send ``PierceFirewall``
======================  ===========================  ========================

The acceptors are set by the composition root. That is how a connection is
handed to the part of the library that owns it without the transport knowing
about it
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import cast

from .._model.config import Credentials, NetworkConfig
from .._model.enums import PeerConnectMode
from .._model.errors import PeerError, RequestTimeoutError
from .._util.clock import Clock, SystemClock, TimerHandle
from .._util.config_view import ConfigView
from .._util.log import FieldLogger, LogFields
from .._util.tasks import TaskScope
from .._util.tickets import TicketGenerator
from .._util.waiters import Expectation, KeyedWaiters, wait_first
from ..protocol import messages as m
from ..protocol.codec import Channel
from .connection import ConnectionLabel, FileConnection, MessageConnection
from .constants import (
    MAX_CONNECT_REQUESTS,
    NO_ADDRESS,
    PEER_CONNECT_TIMEOUT,
    PEER_INDIRECT_CONNECT_TIMEOUT,
    PEER_LATE_CONNECT_TIMEOUT,
    PEER_READ_TIMEOUT,
    PEER_UNUSED_TIMEOUT,
)
from .decoder import Decoder
from .errors import ConnectionLost
from .handshake import InitMessage, write_init
from .limits import RateLimits
from .requests import RequestRegistry
from .router import Router
from .server_link import ServerLink
from .types import Endpoint, PeerKind

__all__ = [
    'IncomingPeer',
    'PeerConnector',
    'Streams',
]

logger = FieldLogger(__name__)

PeerConnection = MessageConnection | FileConnection

_Attempt = asyncio.Task[PeerConnection | None]
"""One way to connect, without a result when it failed"""


@dataclass(frozen=True, slots=True)
class Streams:
    """An open connection of which the first message has been sent or read"""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    obfuscated: bool

    def close(self) -> None:
        if not self.writer.is_closing():
            self.writer.close()


@dataclass(frozen=True, slots=True)
class IncomingPeer:
    """A connection that a peer asked for, ready to be taken over

    Or the additional one of a race, that we asked for and do not need. It is
    treated the same way, the peer may use it
    """

    username: str
    kind: PeerKind
    connection: PeerConnection
    ticket: int
    indirect: bool
    """The server asked us to connect, the peer did not connect to us"""


Acceptor = Callable[[IncomingPeer], None]


def select_port(port: int | None, obfuscated_port: int | None, *, prefer_obfuscated: bool) -> Endpoint | None:
    """Pick the port to connect to, ``None`` if the peer has none

    A port of 0 means that the peer does not listen on it
    """
    plain = port or 0
    obfuscated = obfuscated_port or 0
    if plain and obfuscated:
        return Endpoint('', obfuscated, True) if prefer_obfuscated else Endpoint('', plain, False)
    if plain:
        return Endpoint('', plain, False)
    if obfuscated:
        return Endpoint('', obfuscated, True)
    return None


class PeerConnector:
    """Makes and receives the connections to peers"""

    def __init__(
        self,
        config: ConfigView[NetworkConfig],
        credentials: ConfigView[Credentials],
        link: ServerLink,
        requests: RequestRegistry,
        limits: RateLimits,
        tickets: TicketGenerator,
        decoder: Decoder,
        scope: TaskScope,
        clock: Clock | None = None,
    ) -> None:
        self._config: ConfigView[NetworkConfig] = config
        self._credentials: ConfigView[Credentials] = credentials
        self._link: ServerLink = link
        self._requests: RequestRegistry = requests
        self._limits: RateLimits = limits
        self._tickets: TicketGenerator = tickets
        self._decoder: Decoder = decoder
        self._scope: TaskScope = scope
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._acceptors: dict[PeerKind, Acceptor] = {}
        self._pierce: KeyedWaiters[int, Streams] = KeyedWaiters(self._clock, strict=scope.strict)
        self._fulfilling: int = 0

    def __len__(self) -> int:
        """Connections and addresses being waited for, empty when idle"""
        return len(self._pierce)

    def register_handlers(self, router: Router) -> None:
        router.register(m.ConnectToPeer.Response, self._on_connect_to_peer, owner='connector')

    def set_acceptor(self, kind: PeerKind, acceptor: Acceptor) -> None:
        """Set who takes over the incoming connections of a kind"""
        self._acceptors[kind] = acceptor

    async def connect(
        self,
        username: str,
        kind: PeerKind,
        *,
        address: Endpoint | None = None,
    ) -> PeerConnection:
        """Connect to a peer, directly or through the server

        Distributed connections are never raced: many users are tried at once
        already, and the request to the server cannot be taken back when the
        direct connection wins. The other side would get a second connection

        :param address: where the peer is, if known. Otherwise the server
            is asked
        :return: a :class:`.MessageConnection` for peer and distributed
            connections, a :class:`.FileConnection` for file connections
        :raise PeerError: the peer could not be reached
        """
        ticket = self._tickets.next()
        logger.debug(
            "connecting to %s (kind=%s, ticket=%d)", username, kind.value, ticket, extra=_fields(username, kind)
        )

        if self._config().connect_mode is PeerConnectMode.RACE and kind is not PeerKind.DISTRIBUTED:
            return await self._race(ticket, username, kind, address)

        return await self._fallback(ticket, username, kind, address)

    async def accept(self, streams: Streams, init: InitMessage) -> None:
        """Take over a connection that a peer made to us and that sent ``init``

        Called by the listener. ``PeerInit`` is the peer connecting to us,
        ``PierceFirewall`` is the answer to our ``ConnectToPeer``
        """
        if isinstance(init, m.PeerInit.Request):
            try:
                kind = PeerKind(init.typ)
            except ValueError:
                logger.debug(
                    "unknown connection type %r from %s", init.typ, init.username, extra={'username': init.username}
                )
                streams.close()
                return

            connection = self._make_connection(kind, init.username, streams, 'incoming')
            self._deliver(IncomingPeer(init.username, kind, connection, init.ticket, indirect=False))

        elif self._pierce.resolve(init.ticket, streams) == 0:
            logger.debug("unknown ticket in pierce firewall message : %d", init.ticket)
            streams.close()

    def _deliver(self, incoming: IncomingPeer) -> None:
        acceptor = self._acceptors.get(incoming.kind)
        if acceptor is None:
            logger.warning("%s unsupported connection type, closing", incoming.connection)
            incoming.connection.abort()
            return

        try:
            acceptor(incoming)
        except Exception:
            logger.exception("%s failed to accept incoming connection", incoming.connection)
            incoming.connection.abort()
            if self._scope.strict:
                raise

    # Outgoing

    async def _fallback(self, ticket: int, username: str, kind: PeerKind, address: Endpoint | None) -> PeerConnection:
        try:
            return await self._direct(ticket, username, kind, address)
        except (PeerError, ConnectionLost) as exc:
            logger.debug("direct connection to %s failed : %r", username, exc, extra=_fields(username, kind))

        try:
            return await self._indirect(ticket, username, kind)
        except (PeerError, ConnectionLost) as exc:
            raise PeerError(f"failed to connect to {username} (kind={kind.value}, ticket={ticket})") from exc

    async def _race(self, ticket: int, username: str, kind: PeerKind, address: Endpoint | None) -> PeerConnection:
        """Try both ways at once, the first connection that arrives wins

        The request to the server cannot be taken back: the peer may connect
        after the direct connection was made, and choose to send its messages
        over that connection. The other way around, a peer that has our
        ``PeerInit`` may choose the direct one. So for peer connections the
        other one is not closed, see :meth:`_keep`

        Every connection that an attempt makes is returned to the caller,
        handed to the acceptor or closed, whatever happens in between: the
        caller is cancelled, the other attempt fails or succeeds as well
        """
        tasks: list[_Attempt] = []
        winner: PeerConnection | None = None
        try:
            tasks.append(
                self._scope.spawn(
                    self._attempt(lambda: self._direct(ticket, username, kind, address), username, kind),
                    name=f'direct-{username}-{kind.value}',
                )
            )
            tasks.append(
                self._scope.spawn(
                    self._attempt(lambda: self._indirect(ticket, username, kind), username, kind),
                    name=f'indirect-{username}-{kind.value}',
                )
            )

            first = await self._first(tasks)
            if first is None:
                raise PeerError(f"failed to connect to {username} (kind={kind.value}, ticket={ticket})")

            direct, indirect = tasks
            winner = first.result()
            assert winner is not None
            other = indirect if first is direct else direct
            # A direct attempt that is not done did not send its PeerInit yet,
            # the peer does not know who it is from and cannot use it
            if kind is PeerKind.PEER and (other is indirect or other.done()):
                self._keep(other, username, ticket)
                return winner

            # It has to be over before the winner is handed out: it may have a
            # connection of its own by now
            other.cancel()
            await asyncio.wait([other])
            _abort_result(other)
            return winner

        except BaseException:
            # No await in here: this also runs when the caller is cancelled
            # again while it is cleaning up
            if winner is not None:
                winner.abort()
            _abandon(tasks)
            raise

    @staticmethod
    async def _first(tasks: list[_Attempt]) -> _Attempt | None:
        """The first attempt that makes a connection, ``None`` if none does

        When both made one the direct connection is preferred
        """
        pending = set(tasks)
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            made = [task for task in tasks if task in done and task.result() is not None]
            if made:
                return made[0]

        return None

    def _keep(self, attempt: _Attempt, username: str, ticket: int) -> None:
        """Let the other attempt of a race finish, for a limited time

        Its connection goes to the acceptor, as one that nobody here asked for
        """
        timer = self._clock.call_later(PEER_LATE_CONNECT_TIMEOUT, attempt.cancel)
        attempt.add_done_callback(partial(self._kept, timer, username, ticket))

    def _kept(self, timer: TimerHandle, username: str, ticket: int, attempt: _Attempt) -> None:
        timer.cancel()
        if attempt.cancelled() or attempt.exception() is not None:
            return

        connection = attempt.result()
        if connection is not None:
            logger.debug("%s kept as an additional connection", connection)
            self._deliver(IncomingPeer(username, PeerKind.PEER, connection, ticket, indirect=False))

    @staticmethod
    async def _attempt(
        attempt: Callable[[], Awaitable[PeerConnection]], username: str, kind: PeerKind
    ) -> PeerConnection | None:
        """Run one way to connect, a failure is not an error of the task

        The attempt is made here and not by the caller, so that no coroutine is
        left that was never awaited when the task could not be started
        """
        try:
            return await attempt()
        except (PeerError, ConnectionLost) as exc:
            logger.debug("connection attempt to %s failed : %r", username, exc, extra=_fields(username, kind))
            return None

    async def _direct(self, ticket: int, username: str, kind: PeerKind, address: Endpoint | None) -> PeerConnection:
        """Connect to the peer and send ``PeerInit``"""
        endpoint = address if address is not None else await self._find(username)
        streams = await self._open(endpoint, kind, username)
        try:
            await write_init(
                streams.writer,
                m.PeerInit.Request(self._credentials().username, kind.value, ticket),
                obfuscated=streams.obfuscated,
            )
        except BaseException as exc:
            streams.close()
            if isinstance(exc, OSError):
                raise PeerError(f"failed to send the init message to {username}") from exc
            raise

        return self._make_connection(kind, username, streams, 'outgoing')

    async def _indirect(self, ticket: int, username: str, kind: PeerKind) -> PeerConnection:
        """Ask the server to make the peer connect to us"""
        async with self._pierce.expect(ticket) as pierced:
            try:
                streams = await self._await_pierce(pierced, ticket, username, kind)
            except BaseException:
                _close_unclaimed(pierced)
                raise

        return self._make_connection(kind, username, streams, 'incoming, indirect')

    async def _await_pierce(
        self,
        pierced: Expectation[int, Streams],
        ticket: int,
        username: str,
        kind: PeerKind,
    ) -> Streams:
        """Wait for the peer to connect or the server to say it cannot"""
        async with self._requests.expect(m.CannotConnect.Response, key=ticket) as refused:
            try:
                self._link.send_nowait(m.ConnectToPeer.Request(ticket, username, kind.value))
            except ConnectionLost as exc:
                raise PeerError("not connected to the server") from exc

            try:
                winner, value = await wait_first(pierced, refused.expectation, timeout=PEER_INDIRECT_CONNECT_TIMEOUT)
            except TimeoutError as exc:
                raise PeerError(f"indirect connection to {username} timed out (ticket={ticket})") from exc
            except ConnectionLost as exc:
                raise PeerError("the server connection ended") from exc

        if winner is not pierced:
            raise PeerError(f"{username} cannot be reached, the server says so (ticket={ticket})")

        return cast(Streams, value)

    async def _find(self, username: str) -> Endpoint:
        """Ask the server where a peer is, with the port to connect to

        The question is shared with everyone else who asks for the address of
        the user in this session
        """
        try:
            reply = await self._link.request(
                m.GetPeerAddress.Request(username), m.GetPeerAddress.Response, key=username, share=True
            )
        except RequestTimeoutError as exc:
            raise PeerError(f"the server did not say where {username} is") from exc
        except ConnectionLost as exc:
            raise PeerError("not connected to the server") from exc

        if reply.ip == NO_ADDRESS:
            raise PeerError(f"no address for user {username}")

        endpoint = select_port(reply.port, reply.obfuscated_port, prefer_obfuscated=self._config().obfuscate)
        if endpoint is None:
            raise PeerError(f"no valid ports for user {username}")

        return Endpoint(reply.ip, endpoint.port, endpoint.obfuscated)

    async def _open(self, endpoint: Endpoint, kind: PeerKind, username: str) -> Streams:
        logger.debug("%s connecting", ConnectionLabel(endpoint.host, endpoint.port, kind, username))
        try:
            async with self._clock.timeout(PEER_CONNECT_TIMEOUT):
                reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        except (OSError, TimeoutError) as exc:
            raise PeerError(f"failed to connect to {endpoint.host}:{endpoint.port}") from exc

        return Streams(reader, writer, endpoint.obfuscated)

    def _make_connection(self, kind: PeerKind, username: str, streams: Streams, how: str) -> PeerConnection:
        """Turn the streams into the connection that the kind needs

        Distributed and file connections are obfuscated for the init message
        only

        :param how: who made the connection, for the log
        """
        if kind is PeerKind.FILE:
            file_connection = FileConnection(
                streams.reader, streams.writer, username=username, limits=self._limits, clock=self._clock
            )
            logger.debug("%s connected (%s)", file_connection, how)
            return file_connection

        connection = MessageConnection(
            streams.reader,
            streams.writer,
            Channel.PEER if kind is PeerKind.PEER else Channel.DISTRIBUTED,
            decoder=self._decoder,
            clock=self._clock,
            username=username,
            obfuscated=streams.obfuscated and kind is PeerKind.PEER,
            read_timeout=PEER_READ_TIMEOUT,
            unused_timeout=PEER_UNUSED_TIMEOUT if kind is PeerKind.PEER else None,
            budget=self._decoder.frames,
        )
        logger.debug("%s connected (%s%s)", connection, how, ', obfuscated' if connection.obfuscated else '')
        return connection

    # Incoming, asked for by the server

    def _on_connect_to_peer(self, message: m.ConnectToPeer.Response, connection: MessageConnection) -> None:
        if self._fulfilling >= MAX_CONNECT_REQUESTS:
            logger.warning(
                "too many connect requests, refusing request from %s",
                message.username,
                extra={'username': message.username},
            )
            self._refuse(message)
            return

        self._fulfilling += 1
        task = self._scope.spawn(self._fulfil(message), name=f'connect-to-peer-{message.username}-{message.ticket}')
        task.add_done_callback(self._fulfilled)

    def _fulfilled(self, task: asyncio.Task[None]) -> None:
        self._fulfilling -= 1

    async def _fulfil(self, request: m.ConnectToPeer.Response) -> None:
        """Connect to a peer the server says wants us to, pierce its firewall"""
        try:
            kind = PeerKind(request.typ)
            endpoint = select_port(request.port, request.obfuscated_port, prefer_obfuscated=self._config().obfuscate)
            if endpoint is None:
                raise PeerError(f"no valid ports for user {request.username}")

            streams = await self._open(Endpoint(request.ip, endpoint.port, endpoint.obfuscated), kind, request.username)
            try:
                await write_init(
                    streams.writer, m.PeerPierceFirewall.Request(request.ticket), obfuscated=streams.obfuscated
                )
            except BaseException as exc:
                streams.close()
                if isinstance(exc, OSError):
                    raise PeerError(f"failed to pierce the firewall of {request.username}") from exc
                raise

        except (PeerError, ValueError) as exc:
            logger.debug(
                "failed to fulfil connect request from %s : %s",
                request.username,
                exc,
                extra={'username': request.username},
            )
            self._refuse(request)
            return

        connection = self._make_connection(kind, request.username, streams, 'outgoing, indirect')
        self._deliver(IncomingPeer(request.username, kind, connection, request.ticket, indirect=True))

    def _refuse(self, request: m.ConnectToPeer.Response) -> None:
        try:
            self._link.send_nowait(m.CannotConnect.Request(ticket=request.ticket, username=request.username))
        except ConnectionLost:
            logger.debug(
                "failed to report %s as unreachable : not connected to the server",
                request.username,
                extra={'username': request.username},
            )


def _fields(username: str, kind: PeerKind) -> LogFields:
    """The fields of a line about a user when there is no connection yet"""
    return {'username': username, 'connection_type': kind.value}


def _abandon(tasks: list[_Attempt]) -> None:
    """Stop the attempts and close whatever connection they end up with"""
    for task in tasks:
        task.cancel()
        task.add_done_callback(_abort_result)


def _abort_result(task: _Attempt) -> None:
    if task.cancelled() or task.exception() is not None:
        return
    connection = task.result()
    if connection is not None:
        connection.abort()


def _close_unclaimed(pierced: Expectation[int, Streams]) -> None:
    """Close a connection that arrived while nobody was left to take it"""
    try:
        pierced.result().close()
    except (asyncio.InvalidStateError, asyncio.CancelledError):
        pass
