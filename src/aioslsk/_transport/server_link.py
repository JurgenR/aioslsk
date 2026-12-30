"""The connection to the server: connect, log in, read, keep alive"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import socket
from collections.abc import Callable, Hashable
from typing import TypeVar

from .._model.config import Credentials, NetworkConfig
from .._model.errors import AuthenticationError
from .._util.clock import Clock, SystemClock
from .._util.config_view import ConfigView
from .._util.tasks import TaskScope
from .._util.timers import BackgroundTask
from ..protocol import messages as m
from ..protocol.codec import Channel
from ..protocol.primitives import MessageDataclass, calc_md5
from .connection import MessageConnection
from .constants import (
    SERVER_CONNECT_TIMEOUT,
    SERVER_KEEPALIVE_COUNT,
    SERVER_KEEPALIVE_IDLE,
    SERVER_KEEPALIVE_INTERVAL,
    SERVER_LOGIN_TIMEOUT,
    SERVER_PING_INTERVAL,
    SERVER_READ_TIMEOUT,
    SERVER_REQUEST_TIMEOUT,
)
from .decoder import Decoder
from .errors import ConnectionLost
from .requests import NO_KEY, RequestRegistry
from .router import Router
from .server_requests import ServerRequests
from .types import CloseReason

__all__ = [
    'ClientVersion',
    'LoginResult',
    'ServerLink',
]

logger = logging.getLogger(__name__)

R = TypeVar('R', bound=MessageDataclass)

CLIENT_VERSION: int = 175
MINOR_VERSION: int = 1

KEEPALIVE_OPTIONS: tuple[tuple[str, int], ...] = (
    ('TCP_KEEPIDLE', SERVER_KEEPALIVE_IDLE),
    ('TCP_KEEPALIVE', SERVER_KEEPALIVE_IDLE),  # the name of the one above on macOS
    ('TCP_KEEPINTVL', SERVER_KEEPALIVE_INTERVAL),
    ('TCP_KEEPCNT', SERVER_KEEPALIVE_COUNT),
    # There are no checks while sent data is not acknowledged, this is the
    # longest time to wait for that, in milliseconds
    ('TCP_USER_TIMEOUT', (SERVER_KEEPALIVE_IDLE + SERVER_KEEPALIVE_INTERVAL * SERVER_KEEPALIVE_COUNT) * 1000),
)
"""Options of a socket and their values, not every platform has all of them"""


@dataclass(frozen=True, slots=True)
class ClientVersion:
    """The version that is announced to the server at login"""

    version: int = CLIENT_VERSION
    minor: int = MINOR_VERSION


@dataclass(frozen=True, slots=True)
class LoginResult:
    """What the server says about a successful login"""

    greeting: str
    ip: str
    privileged: bool | None


def enable_keepalive(sock: socket.socket) -> None:
    """Let the operating system check whether the other end is still there

    Reading fails when it is not. Our own pings do not tell: the server does
    not answer them
    """
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    for name, value in KEEPALIVE_OPTIONS:
        option = getattr(socket, name, None)
        if option is not None:
            options.append((socket.IPPROTO_TCP, option, value))

    for level, option, value in options:
        try:
            sock.setsockopt(level, option, value)

        except OSError as exc:
            logger.debug("failed to set keepalive option %d : %r", option, exc)


class ServerLink:
    """The connection to the server

    :meth:`login` is a handshake, like the init message of a peer: it reads
    its reply directly and the router is not involved. :meth:`start_reading`
    then starts the reader loop. What the server sends right after the login
    reply waits in the stream until then, so nothing is lost, and everything
    that has to be set up after logging in can be done first

    When the connection ends the requests that wait for the server fail at
    once with :class:`.ConnectionLost`, and then :attr:`closed` is emitted
    with the reason. Reconnecting is up to whoever listens
    """

    def __init__(
        self,
        config: ConfigView[NetworkConfig],
        router: Router,
        requests: RequestRegistry,
        decoder: Decoder,
        scope: TaskScope,
        clock: Clock | None = None,
    ) -> None:
        self._on_closed: Callable[[CloseReason], None] | None = None
        self._config: ConfigView[NetworkConfig] = config
        self._router: Router = router
        self._requests: RequestRegistry = requests
        self._asker: ServerRequests = ServerRequests(self, requests, scope)
        self._decoder: Decoder = decoder
        self._scope: TaskScope = scope
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._connection: MessageConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._finished: bool = True
        self._keepalive: BackgroundTask = BackgroundTask(
            scope, SERVER_PING_INTERVAL, self._ping, name='server-keepalive', preempt_wait=True
        )

    def set_close_handler(self, handler: Callable[[CloseReason], None]) -> None:
        """Call ``handler`` when a connection that was made ends, and not when
        it is closed by :meth:`close`. It updates state or starts a task and
        does not raise
        """
        self._on_closed = handler

    @property
    def connected(self) -> bool:
        return self._connection is not None and not self._connection.closed.done()

    @property
    def local_ip(self) -> str:
        """Our address on the connection to the server, which is the one the
        router knows us by
        """
        return self._require().local_host

    @property
    def generation(self) -> int:
        """Which connection to the server this is, for the registry"""
        return self._require().generation

    async def connect(self) -> None:
        """Open the connection

        :raise ConnectionLost: the server could not be reached
        """
        if self._connection is not None and not self._finished:
            raise RuntimeError("already connected")

        config = self._config()
        logger.debug("connecting to server %s:%d", config.server_host, config.server_port)
        try:
            async with self._clock.timeout(SERVER_CONNECT_TIMEOUT):
                reader, writer = await asyncio.open_connection(config.server_host, config.server_port)
        except (OSError, TimeoutError) as exc:
            raise ConnectionLost(CloseReason.CONNECT_FAILED, f"{config.server_host}:{config.server_port}") from exc

        connection = MessageConnection(
            reader,
            writer,
            Channel.SERVER,
            decoder=self._decoder,
            clock=self._clock,
            read_timeout=SERVER_READ_TIMEOUT,
        )
        logger.debug("%s connected", connection)
        enable_keepalive(writer.get_extra_info('socket'))
        connection.generation = self._requests.begin_session()
        self._connection = connection
        self._reader = None  # the one of the previous connection is not this connection's
        self._finished = False

    async def login(self, credentials: Credentials, version: ClientVersion = ClientVersion()) -> LoginResult:
        """Log in and read the reply

        :raise AuthenticationError: the server refused, with its reason
        :raise ConnectionLost: the connection ended before the server answered,
            which is what the server does to an address that is banned
        """
        connection = self._require()
        request = m.Login.Request(
            username=credentials.username,
            password=credentials.password,
            client_version=version.version,
            md5hash=calc_md5(credentials.username + credentials.password),
            minor_version=version.minor,
        )

        try:
            await connection.send(request)
            async with self._clock.timeout(SERVER_LOGIN_TIMEOUT):
                reply = await connection.receive()
        except TimeoutError as exc:
            await self.close(CloseReason.TIMEOUT)
            raise ConnectionLost(CloseReason.TIMEOUT, "the server did not answer the login") from exc
        except ConnectionLost as exc:
            await self.close(exc.reason)
            raise

        if reply is None:
            await self.close(CloseReason.EOF)
            raise ConnectionLost(CloseReason.EOF, "the server closed the connection before answering the login")

        if not isinstance(reply, m.Login.Response):
            await self.close(CloseReason.PROTOCOL_ERROR)
            raise ConnectionLost(CloseReason.PROTOCOL_ERROR, f"expected the login reply, got {type(reply).__name__}")

        if not reply.success:
            await self.close(CloseReason.REQUESTED)
            raise AuthenticationError(reply.reason or '')

        return LoginResult(greeting=reply.greeting or '', ip=reply.ip or '', privileged=reply.privileged)

    def start_reading(self) -> None:
        """Start the reader loop and the keepalive"""
        connection = self._require()
        if self._reader is not None and not self._reader.done():
            return

        self._reader = self._scope.spawn(self._read(connection), name='server-reader')
        self._keepalive.start()

    def send_nowait(self, *messages: MessageDataclass) -> None:
        """Write messages into the buffer, in order

        :raise ConnectionLost: not connected
        """
        self._require().send_nowait(*messages)

    async def request(
        self,
        message: MessageDataclass,
        reply_type: type[R],
        *,
        key: Hashable = NO_KEY,
        share: bool = False,
        timeout: float = SERVER_REQUEST_TIMEOUT,
    ) -> R:
        """Send a request and return the reply, see :class:`.ServerRequests`

        :raise RequestTimeoutError: no reply came within ``timeout`` seconds
        :raise ConnectionLost: not connected, or the connection closed first
        """
        return await self._asker.request(message, reply_type, key=key, share=share, timeout=timeout)

    async def send(self, *messages: MessageDataclass) -> None:
        """Write messages and wait until they have left the buffer

        :raise ConnectionLost: not connected, or writing failed
        """
        await self._require().send(*messages)

    async def close(self, reason: CloseReason = CloseReason.REQUESTED) -> None:
        """Close the connection and wait for the reader to finish

        :attr:`closed` is emitted once per connection, also when the
        connection was closed before the reader loop started
        """
        connection = self._connection
        if connection is None:
            return

        keepalive = self._keepalive.cancel()
        await connection.close(reason)

        reader = self._reader
        if reader is not None and reader is not asyncio.current_task():
            await asyncio.wait([reader])
        else:
            # Nobody was reading: whoever called connect() and login() has
            # the failure in hand, so the listeners are not told
            self._finish(connection, connection.close_reason or reason, notify=reader is not None)

        if keepalive is not None and keepalive is not asyncio.current_task():
            await asyncio.wait([keepalive])

    def _require(self) -> MessageConnection:
        connection = self._connection
        if connection is None:
            raise ConnectionLost(CloseReason.UNKNOWN, "not connected to the server")

        if connection.closed.done():
            raise ConnectionLost(connection.closed.result(), "not connected to the server")

        return connection

    async def _read(self, connection: MessageConnection) -> None:
        reason = CloseReason.UNKNOWN
        try:
            async for message in connection.messages():
                await self._router.dispatch(message, connection)
            reason = connection.close_reason or CloseReason.EOF
        except ConnectionLost as exc:
            reason = exc.reason
        except asyncio.CancelledError:
            reason = CloseReason.REQUESTED
            raise
        finally:
            self._keepalive.cancel()
            await connection.close(reason)
            self._finish(connection, connection.close_reason or reason, notify=True)

    def _finish(self, connection: MessageConnection, reason: CloseReason, *, notify: bool) -> None:
        """Fail the requests waiting for the server and tell the listeners"""
        if self._finished or connection is not self._connection:
            return

        self._finished = True
        self._requests.fail_server(connection.generation, ConnectionLost(reason, "the server connection ended"))
        if notify and self._on_closed is not None:
            self._on_closed(reason)

    async def _ping(self) -> None:
        if self.connected:
            self.send_nowait(m.Ping.Request())
