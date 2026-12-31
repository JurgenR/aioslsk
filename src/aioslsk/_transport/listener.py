"""The listening ports: accept connections and read their first message"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
import socket
import sys

from .._model.config import NetworkConfig
from .._model.enums import ListenErrorMode
from .._util.clock import Clock, SystemClock
from .._util.config_view import ConfigView
from .._util.log import FieldLogger
from .._util.tasks import TaskScope, run_to_completion
from ..protocol.errors import ProtocolError
from .connector import PeerConnector, Streams
from .constants import DEFAULT_LISTENING_HOST, MAX_HANDSHAKES, PEER_INIT_TIMEOUT
from .errors import ListenError
from .handshake import read_init
from .server_link import ServerLink
from .upnp import AsyncUpnpClient, PortMapper, UpnpClient

__all__ = ['Listener']

logger = FieldLogger(__name__)


@dataclass(slots=True)
class _Port:
    obfuscated: bool
    server: asyncio.Server | None = None
    port: int = 0
    """The port that is open, 0 if it is not"""


class Listener:
    """Accepts the connections that peers make to us

    Each accepted connection has :data:`PEER_INIT_TIMEOUT` seconds to send its
    first message, and at most :data:`MAX_HANDSHAKES` can be waiting to do so.
    The connection and its first message are then handed to the connector

    Every connection that is accepted belongs to the listener until the
    connector has taken it over, whatever happens to the task that handles it:
    :meth:`close` closes the ones that are still in the listener's hands
    """

    def __init__(
        self,
        config: ConfigView[NetworkConfig],
        connector: PeerConnector,
        link: ServerLink,
        scope: TaskScope,
        clock: Clock | None = None,
        upnp: UpnpClient | None = None,
    ) -> None:
        self._config: ConfigView[NetworkConfig] = config
        self._connector: PeerConnector = connector
        self._scope: TaskScope = scope
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._plain: _Port = _Port(obfuscated=False)
        self._obfuscated: _Port = _Port(obfuscated=True)
        self._waiting: set[Streams] = set()
        """Accepted connections that wait for their first message"""
        self._handing: set[Streams] = set()
        """Connections that are being handed to the connector"""
        self._mapper: PortMapper = PortMapper(
            scope,
            upnp if upnp is not None else AsyncUpnpClient(),
            lambda: self.ports,
            lambda: link.local_ip,
        )

    @property
    def ports(self) -> tuple[int, int]:
        """The open ports: plain and obfuscated, 0 for one that is not open"""
        return self._plain.port, self._obfuscated.port

    @property
    def handshakes(self) -> int:
        """Connections that are waiting to send their first message"""
        return len(self._waiting)

    async def bind(self) -> None:
        """Open the listening ports

        :raise ListenError: the ports that could not be opened are more than the
            error mode of the config allows. Whatever was opened is closed again
        """
        config = self._config()
        wanted = [
            (self._plain, config.listening_port),
            (self._obfuscated, config.obfuscated_port),
        ]
        try:
            results = await asyncio.gather(
                *[self._open(port, number) for port, number in wanted if number is not None],
                return_exceptions=True,
            )
        except BaseException:
            # Cancelled: what was opened is not for anybody
            self.close()
            raise
        failed = [result for result in results if isinstance(result, BaseException)]
        for failure in failed:
            if not isinstance(failure, OSError):
                self.close()
                raise failure

        problem = self._problem(config, failed_plain=self._plain.server is None, failed=len(failed), count=len(results))
        if problem is not None:
            self.close()
            raise ListenError(problem)

    def start_upnp(self) -> None:
        """Keep the ports mapped on the router, if the config asks for it"""
        if self._config().upnp:
            self._mapper.start()

    def stop_upnp(self) -> None:
        self._mapper.stop()

    def close(self) -> None:
        """Stop listening and close the connections that are still waiting

        Connections that were handed to the connector are not touched. The
        sockets are closed right away. Waiting for the server to be closed is
        not an option: it waits for the accepted connections, which belong to
        somebody else by now
        """
        self._mapper.stop()
        for streams in [*self._waiting, *self._handing]:
            self._abandon(streams)

        for port in (self._plain, self._obfuscated):
            server, port.server, port.port = port.server, None, 0
            if server is not None:
                server.close()

    @staticmethod
    def _problem(config: NetworkConfig, *, failed_plain: bool, failed: int, count: int) -> str | None:
        if not failed:
            return None

        match config.listen_error_mode:
            case ListenErrorMode.ALL:
                return "failed to open any listening port" if failed == count else None
            case ListenErrorMode.ANY:
                return "one or more listening ports failed to open"
            case ListenErrorMode.CLEAR:
                return (
                    "failed to open the plain listening port"
                    if config.listening_port is not None and failed_plain
                    else None
                )

    async def _open(self, port: _Port, number: int) -> None:
        # Not to be interrupted: ``start_server`` that is cancelled after it
        # made its sockets leaks them, nobody has the server to close
        server = await run_to_completion(
            asyncio.start_server(
                partial(self._accepted, port.obfuscated),
                DEFAULT_LISTENING_HOST,
                number,
                family=socket.AF_INET,
                reuse_address=sys.platform != 'win32',
            ),
            discard=asyncio.Server.close,
        )
        port.server = server
        port.port = int(server.sockets[0].getsockname()[1])
        logger.info("listening on port %d (obfuscated=%s)", port.port, port.obfuscated)

    def _accepted(self, obfuscated: bool, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Not a coroutine: the connection becomes a task of the scope, not of asyncio
        streams = Streams(reader, writer, obfuscated)
        if len(self._waiting) >= MAX_HANDSHAKES or self._scope.closing:
            logger.warning("too many pending incoming connections, refusing connection")
            streams.close()
            return

        # Owned before the task exists: a task that is cancelled before it
        # starts never runs, and the callback still closes the streams
        self._waiting.add(streams)
        try:
            task = self._scope.spawn(self._handshake(streams), name='handshake')
        except BaseException:
            self._abandon(streams)
            raise

        task.add_done_callback(lambda _: self._abandon(streams))

    def _abandon(self, streams: Streams) -> None:
        """Close streams that are still ours, handing over is the exception"""
        owned = streams in self._waiting or streams in self._handing
        self._waiting.discard(streams)
        self._handing.discard(streams)
        if owned:
            streams.close()

    async def _handshake(self, streams: Streams) -> None:
        try:
            async with self._clock.timeout(PEER_INIT_TIMEOUT):
                init = await read_init(streams.reader, obfuscated=streams.obfuscated)
        except (TimeoutError, ProtocolError, OSError) as exc:
            logger.debug("invalid initialisation message on incoming connection : %r", exc)
            return  # still ours when the task ends, so it is closed then

        if init is None:
            return

        # Waiting is over, so it no longer counts against the limit. The
        # connection is ours until the connector has it: when this fails or is
        # cancelled it is closed
        self._waiting.discard(streams)
        self._handing.add(streams)
        await self._connector.accept(streams, init)
        self._handing.discard(streams)
