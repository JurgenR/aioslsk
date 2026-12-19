from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace

import pytest
import pytest_asyncio

from aioslsk._model.config import NetworkConfig
from aioslsk._model.enums import ListenErrorMode
from aioslsk._transport.connector import Streams
from aioslsk._transport.constants import MAX_HANDSHAKES, PEER_INIT_TIMEOUT
from aioslsk._transport.errors import ListenError
from aioslsk._transport.handshake import InitMessage, write_init
from aioslsk._transport.listener import Listener
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol.messages import PeerInit, PeerPierceFirewall
from tests.waiting import eventually, let_the_loop_run

from .helpers import LOCALHOST, socket_pair


class FakeConnector:
    """Takes what the listener hands over, closing the connections"""

    def __init__(self) -> None:
        self.accepted: list[tuple[Streams, InitMessage]] = []
        self.gate: asyncio.Event | None = None
        """When set, accepting waits for it to be set"""
        self.keep: bool = False
        """Take the connection over, which means not closing it"""

    async def accept(self, streams: Streams, init: InitMessage) -> None:
        self.accepted.append((streams, init))
        if self.gate is not None:
            await self.gate.wait()
        if not self.keep:
            streams.close()


@pytest.fixture
def connector() -> FakeConnector:
    return FakeConnector()


@pytest.fixture
def make_listener(
    connector: FakeConnector, scope: TaskScope, clock: ManualClock
) -> AsyncIterator[Callable[..., Listener]]:
    created: list[Listener] = []

    def make(**network: object) -> Listener:
        network.setdefault('listening_port', 0)
        network.setdefault('obfuscated_port', 0)
        config = ConfigView.fixed(NetworkConfig(upnp=False, **network))  # type: ignore[arg-type]
        link = SimpleNamespace(local_ip=LOCALHOST)
        listener = Listener(config, connector, link, scope, clock)  # type: ignore[arg-type]
        created.append(listener)
        return listener

    yield make  # type: ignore[misc]

    for listener in created:
        listener.close()


@pytest_asyncio.fixture
async def listener(make_listener: Callable[..., Listener]) -> Listener:
    listener = make_listener()
    await listener.bind()
    return listener


async def connect(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(LOCALHOST, port)


async def close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass


class TestBind:
    async def test_both_ports_are_opened(self, listener: Listener):
        plain, obfuscated = listener.ports

        assert plain and obfuscated and plain != obfuscated

    async def test_a_port_that_is_not_wanted_is_not_opened(self, make_listener: Callable[..., Listener]):
        listener = make_listener(obfuscated_port=None)

        await listener.bind()

        assert listener.ports[0] != 0
        assert listener.ports[1] == 0

    async def test_close_frees_the_ports(self, listener: Listener):
        port = listener.ports[0]

        listener.close()

        assert listener.ports == (0, 0)
        with pytest.raises(OSError):
            await connect(port)

    @pytest.mark.parametrize(
        'mode, taken, fails',
        [
            (ListenErrorMode.ALL, 'plain', False),
            (ListenErrorMode.ALL, 'both', True),
            (ListenErrorMode.ANY, 'plain', True),
            (ListenErrorMode.ANY, 'obfuscated', True),
            (ListenErrorMode.CLEAR, 'plain', True),
            (ListenErrorMode.CLEAR, 'obfuscated', False),
        ],
    )
    async def test_error_modes(
        self, make_listener: Callable[..., Listener], listener: Listener, mode: ListenErrorMode, taken: str, fails: bool
    ):
        plain, obfuscated = listener.ports
        # A port that another listener has is refused on every platform
        second = make_listener(
            listening_port=plain if taken in ('plain', 'both') else 0,
            obfuscated_port=obfuscated if taken in ('obfuscated', 'both') else 0,
            listen_error_mode=mode,
        )
        if fails:
            with pytest.raises(ListenError):
                await second.bind()
            assert second.ports == (0, 0)
        else:
            await second.bind()


class TestHandshake:
    async def test_the_first_message_is_handed_to_the_connector(self, listener: Listener, connector: FakeConnector):
        _, writer = await connect(listener.ports[0])

        await write_init(writer, PeerInit.Request('alice', 'P', 7), obfuscated=False)

        await eventually(lambda: connector.accepted)
        assert connector.accepted[0][1] == PeerInit.Request('alice', 'P', 7)
        assert not connector.accepted[0][0].obfuscated
        await close(writer)

    async def test_obfuscated_port(self, listener: Listener, connector: FakeConnector):
        _, writer = await connect(listener.ports[1])

        await write_init(writer, PeerPierceFirewall.Request(9), obfuscated=True)

        await eventually(lambda: connector.accepted)
        assert connector.accepted[0][1] == PeerPierceFirewall.Request(9)
        assert connector.accepted[0][0].obfuscated
        await close(writer)

    async def test_garbage_closes_the_connection(self, listener: Listener, connector: FakeConnector):
        reader, writer = await connect(listener.ports[0])

        writer.write(b'\xff' * 64)
        await writer.drain()

        assert await asyncio.wait_for(reader.read(), 5) == b''
        assert connector.accepted == []
        assert listener.handshakes == 0
        await close(writer)

    async def test_a_message_that_is_no_init_message_closes_the_connection(
        self, listener: Listener, connector: FakeConnector
    ):
        reader, writer = await connect(listener.ports[0])

        writer.write(b'\x01\x00\x00\x00\x63')  # code 99 of the init channel
        await writer.drain()

        assert await asyncio.wait_for(reader.read(), 5) == b''
        assert connector.accepted == []
        await close(writer)

    async def test_closing_without_a_message(self, listener: Listener, connector: FakeConnector):
        _, writer = await connect(listener.ports[0])
        await eventually(lambda: listener.handshakes == 1)

        await close(writer)

        await eventually(lambda: listener.handshakes == 0)
        assert connector.accepted == []

    async def test_a_silent_connection_is_closed_after_the_timeout(self, listener: Listener, clock: ManualClock):
        reader, writer = await connect(listener.ports[0])
        await eventually(lambda: listener.handshakes == 1)

        await clock.advance(PEER_INIT_TIMEOUT)

        assert await asyncio.wait_for(reader.read(), 5) == b''
        assert listener.handshakes == 0
        await close(writer)

    async def test_too_many_waiting_connections_are_refused(self, listener: Listener, connector: FakeConnector):
        writers = []
        for _ in range(MAX_HANDSHAKES):
            writers.append((await connect(listener.ports[0]))[1])
        await eventually(lambda: listener.handshakes == MAX_HANDSHAKES)

        reader, extra = await connect(listener.ports[0])

        assert await asyncio.wait_for(reader.read(), 5) == b''
        assert listener.handshakes == MAX_HANDSHAKES
        for writer in [extra, *writers]:
            await close(writer)
        await eventually(lambda: listener.handshakes == 0)
        await let_the_loop_run()


class TestOwnership:
    """Every accepted connection is closed, unless the connector took it over"""

    async def test_shutdown_while_waiting_for_the_first_message(self, listener: Listener, scope: TaskScope):
        reader, writer = await connect(listener.ports[0])
        await eventually(lambda: listener.handshakes == 1)

        await scope.close(5)

        assert await asyncio.wait_for(reader.read(), 5) == b''
        assert listener.handshakes == 0
        await close(writer)

    async def test_closing_the_listener_closes_the_waiting_connections(self, listener: Listener):
        reader, writer = await connect(listener.ports[0])
        await eventually(lambda: listener.handshakes == 1)

        listener.close()

        assert await asyncio.wait_for(reader.read(), 5) == b''
        assert listener.handshakes == 0
        await close(writer)

    async def test_cancelled_before_the_handshake_starts(self, listener: Listener):
        async with socket_pair() as (ours, theirs):
            listener._accepted(False, ours.reader, ours.writer)
            assert listener.handshakes == 1

            handshakes = [t for t in asyncio.all_tasks() if t.get_name().endswith('/handshake')]
            assert len(handshakes) == 1
            handshakes[0].cancel()  # it has not run yet
            await eventually(lambda: listener.handshakes == 0)

            assert ours.writer.is_closing()
            assert await asyncio.wait_for(theirs.reader.read(), 5) == b''

    async def test_shutdown_while_the_connection_is_handed_over(
        self, listener: Listener, connector: FakeConnector, scope: TaskScope
    ):
        connector.gate = asyncio.Event()
        reader, writer = await connect(listener.ports[0])
        await write_init(writer, PeerInit.Request('alice', 'P', 7), obfuscated=False)
        await eventually(lambda: connector.accepted)

        await scope.close(5)

        assert await asyncio.wait_for(reader.read(), 5) == b''
        assert connector.accepted[0][0].writer.is_closing()
        await close(writer)

    async def test_a_connection_the_connector_took_is_left_alone(self, listener: Listener, connector: FakeConnector):
        connector.keep = True
        _, writer = await connect(listener.ports[0])
        await write_init(writer, PeerInit.Request('alice', 'P', 7), obfuscated=False)
        await eventually(lambda: connector.accepted)
        await let_the_loop_run()

        streams = connector.accepted[0][0]
        assert not streams.writer.is_closing()
        assert listener.handshakes == 0

        listener.close()  # nothing of the listener's any more
        await let_the_loop_run()
        assert not streams.writer.is_closing()
        streams.close()
        await close(writer)

    async def test_a_connector_that_fails_does_not_leave_the_connection_open(
        self, connector: FakeConnector, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
    ):
        async def failing(streams: Streams, init: InitMessage) -> None:
            raise OSError("boom")

        monkeypatch.setattr(connector, 'accept', failing)
        scope = TaskScope('listener-test', strict=False, clock=clock)
        config = ConfigView.fixed(NetworkConfig(upnp=False, listening_port=0, obfuscated_port=None))
        listener = Listener(config, connector, SimpleNamespace(local_ip=LOCALHOST), scope, clock)  # type: ignore[arg-type]
        await listener.bind()
        try:
            reader, writer = await connect(listener.ports[0])
            await write_init(writer, PeerInit.Request('alice', 'P', 7), obfuscated=False)

            assert await asyncio.wait_for(reader.read(), 5) == b''
            await close(writer)
        finally:
            listener.close()
            await scope.close(5)
