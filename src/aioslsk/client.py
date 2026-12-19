"""The composition root

Everything is built here and nothing does I/O until :meth:`Client.start`. For
now it only goes as far as logging in and accepting and making peer
connections: the services that use them come with later phases
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
from types import TracebackType
from typing import ClassVar, Self

from ._model.config import Config
from ._transport.connector import PeerConnector
from ._transport.decoder import Decoder
from ._transport.limits import RateLimits
from ._transport.listener import Listener
from ._transport.pool import PeerPool
from ._transport.requests import RequestRegistry
from ._transport.router import Router
from ._transport.server_link import ServerLink
from ._transport.types import CloseReason, PeerKind
from ._util.config_view import ConfigView
from ._util.tasks import Once, TaskScope
from ._util.tickets import TicketGenerator
from .protocol import messages as m

__all__ = ["Client"]

logger = logging.getLogger(__name__)

STOP_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` gives the tasks to finish"""


class Client:
    """Entry point of the library

    :param config: the configuration
    """

    _strict: ClassVar[bool] = False
    """Raise what is only logged otherwise, tests switch this on"""

    def __init__(self, config: Config) -> None:
        self._config: ConfigView[Config] = ConfigView.fixed(config)
        self._started: bool = False
        self._shutdown: Once = Once(self._close_everything, name='client/stop')

        self._scope: TaskScope = TaskScope('client', strict=self._strict)
        network = self._config.select(lambda c: c.network)
        credentials = self._config.select(lambda c: c.credentials)

        self._requests: RequestRegistry = RequestRegistry(strict=self._strict)
        self._router: Router = Router(self._requests, strict=self._strict)
        self._decoder: Decoder = Decoder()
        self._limits: RateLimits = RateLimits(network.select(lambda n: n.limits))
        self._tickets: TicketGenerator = TicketGenerator()

        self._link: ServerLink = ServerLink(
            network, self._router, self._requests, self._decoder, self._scope.child('server')
        )
        self._connector: PeerConnector = PeerConnector(
            network,
            credentials,
            self._link,
            self._requests,
            self._limits,
            self._tickets,
            self._decoder,
            self._scope.child('connector'),
        )
        self._listener: Listener = Listener(network, self._connector, self._link, self._scope.child('listener'))
        self._pool: PeerPool = PeerPool(self._connector, self._router, self._requests, self._scope.child('pool'))

        self._connector.register_handlers(self._router)
        self._connector.set_acceptor(PeerKind.PEER, self._pool.adopt)

    async def start(self) -> None:
        """Open the listening ports, connect to the server and log in

        :raise AuthenticationError: the server refused the login
        :raise ConnectionLost: the server could not be reached
        :raise ListenError: the listening ports could not be opened
        """
        if self._started:
            raise RuntimeError("the client has been started already")
        self._started = True

        try:
            await self._listener.bind()
            await self._link.connect()
            await self._link.login(self._config().credentials)

            # Before anything that makes a peer connect to us
            port, obfuscated_port = self._listener.ports
            self._link.send_nowait(
                m.SetListenPort.Request(
                    port, obfuscated_port_amount=1 if obfuscated_port else 0, obfuscated_port=obfuscated_port
                )
            )
            self._link.start_reading()
            self._listener.start_upnp()
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        """Close every connection and stop every task

        Callers that ask while the client is stopping wait for that stop, and
        a caller that is cancelled does not interrupt it. A component that
        fails to close does not keep the others from closing: the failure is
        raised when all of them are done

        :raise ExceptionGroup: more than one component failed to close
        """
        await self._shutdown.run()

    async def _close_everything(self) -> None:
        failures: list[Exception] = []

        async def close(name: str, step: Callable[[], Awaitable[object] | None]) -> None:
            try:
                result = step()
                if result is not None:
                    await result
            except Exception as exc:
                logger.debug("closing %s failed : %r", name, exc)
                failures.append(exc)

        # Nothing new comes in, then what is there is closed, then what runs
        await close('the listener', self._listener.close)
        await close('the peer pool', self._pool.close)
        await close('the server link', lambda: self._link.close(CloseReason.REQUESTED))
        await close('the tasks', lambda: self._scope.close(STOP_TIMEOUT))
        await close('the decoder', self._decoder.close)

        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("failed to stop the client", failures)

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()
