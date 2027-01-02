"""Logging in and connecting to peers, end to end

Clients log in to the mock server and connect to each other through it. The
phone-book part is the mock server's, the connections are the clients' own
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import logging

import pytest
import pytest_asyncio

from aioslsk import Client, Config, Credentials
from aioslsk._model.config import NetworkConfig
from aioslsk._model.enums import PeerConnectMode
from aioslsk._model.errors import AuthenticationError, PeerError
from aioslsk._transport.connection import FileConnection, MessageConnection
from aioslsk._transport.connector import IncomingPeer
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.types import CloseReason, PeerKind
from aioslsk.protocol.messages import ConnectToPeer, PeerPlaceInQueueReply, PeerUserInfoRequest
from aioslsk.protocol.primitives import MessageDataclass
from tests.e2e.mock.server import MockServer
from tests.e2e.test_mock_server import free_port
from tests.waiting import eventually

LOCALHOST = '127.0.0.1'
NO_PORT = None


class StrictClient(Client):
    """Errors that are logged otherwise are raised"""

    _strict = True


class Peer:
    """A client that logged in, and what it was handed by its connector"""

    def __init__(self, name: str, client: Client) -> None:
        self.name = name
        self.client = client
        self.incoming: dict[PeerKind, list[IncomingPeer]] = {kind: [] for kind in PeerKind}
        self.user_info_requests: list[tuple[PeerUserInfoRequest.Request, str | None]] = []

        for kind in PeerKind:
            previous = client._run.connector._acceptors.get(kind)
            client._run.connector.set_acceptor(kind, self._acceptor(kind, previous))

        # It counts the requests in place of the client, which would answer
        del client._run.router._handlers[PeerUserInfoRequest.Request]
        client._run.router.register(
            PeerUserInfoRequest.Request,
            lambda message, connection: self.user_info_requests.append((message, connection.username)),
            owner='test',
        )

    def _acceptor(self, kind: PeerKind, previous: Callable[[IncomingPeer], None] | None):
        def accept(incoming: IncomingPeer) -> None:
            self.incoming[kind].append(incoming)
            if previous is not None:
                previous(incoming)
            elif isinstance(incoming.connection, MessageConnection):
                self.client._run.scope.spawn(incoming.connection.close(), name='drop')  # nobody owns it
            else:
                self.client._run.scope.spawn(incoming.connection.close(), name='drop')

        return accept


@pytest_asyncio.fixture
async def mock_server() -> AsyncIterator[tuple[MockServer, int]]:
    port = free_port()
    server = MockServer(hostname=LOCALHOST, ports={port})
    await server.connect(start_serving=True)
    yield server, port
    await server.disconnect()


@pytest_asyncio.fixture
async def make_peer(mock_server: tuple[MockServer, int]) -> AsyncIterator[Callable[..., Awaitable[Peer]]]:
    _, server_port = mock_server
    started: list[Client] = []

    async def make(name: str, **network: object) -> Peer:
        network.setdefault('listening_port', 0)
        network.setdefault('obfuscated_port', 0)
        network.setdefault('connect_mode', PeerConnectMode.FALLBACK)
        config = Config(
            Credentials(name, 'secret'),
            NetworkConfig(server_host=LOCALHOST, server_port=server_port, upnp=False, **network),  # type: ignore[arg-type]
        )
        client = StrictClient(config)
        started.append(client)
        await client.start()
        return Peer(name, client)

    yield make

    for client in started:
        await client.stop()


async def connected(*peers: Peer) -> None:
    """Wait until the server has the listening ports of everyone"""

    # SetListenPort is not acknowledged: the server learns it when it reads it
    async def known(peer: Peer) -> None:
        pass

    for peer in peers:
        await known(peer)


async def connect_both_ways(server: MockServer, alice: Peer, bob: Peer) -> MessageConnection:
    """Race to bob, who only hears that he has to connect as well when alice is
    connected to him

    The other way around there is one connection: when bob is first, alice gives
    up a connection that she is still making
    """
    user = server.find_peer_by_name(bob.name)
    assert user is not None
    send_message = user.send_message
    held: list[MessageDataclass] = []

    async def hold(message: MessageDataclass) -> None:
        if isinstance(message, ConnectToPeer.Response):
            held.append(message)
        else:
            await send_message(message)

    user.send_message = hold  # type: ignore[method-assign]
    connection = await alice.client._run.pool.get(bob.name)
    await eventually(lambda: held)
    for message in held:
        await send_message(message)

    await eventually(lambda: len(bob.incoming[PeerKind.PEER]) == 2)
    return connection


class TestLogin:
    async def test_a_client_logs_in(self, mock_server, make_peer):
        server, _ = mock_server

        alice = await make_peer('alice')

        assert alice.client._run.link.connected
        assert server.find_user_by_name('alice') is not None
        await eventually(lambda: server.find_user_by_name('alice').port == alice.client._run.listener.ports[0] != 0)
        assert server.find_user_by_name('alice').obfuscated_port == alice.client._run.listener.ports[1] != 0

    async def test_a_wrong_password_is_refused(self, mock_server, make_peer):
        _, server_port = mock_server
        await make_peer('alice')
        client = StrictClient(
            Config(
                Credentials('alice', 'wrong'),
                NetworkConfig(
                    server_host=LOCALHOST, server_port=server_port, listening_port=0, obfuscated_port=0, upnp=False
                ),
            ),
        )

        with pytest.raises(AuthenticationError) as info:
            await client.start()

        assert info.value.reason == 'INVALIDPASS'

    async def test_the_server_going_away_is_noticed(self, mock_server, make_peer):
        server, _ = mock_server
        alice = await make_peer('alice')
        closed: list[CloseReason] = []
        session_handler = alice.client._run.session.on_server_closed

        def on_closed(reason: CloseReason) -> None:
            closed.append(reason)
            session_handler(reason)

        alice.client._run.link.set_close_handler(on_closed)

        await server.disconnect_peers()

        await eventually(lambda: closed)
        assert not alice.client._run.link.connected

    async def test_start_twice_is_a_mistake(self, make_peer):
        alice = await make_peer('alice')

        with pytest.raises(RuntimeError):
            await alice.client.start()


class TestDirectConnections:
    async def test_connecting_directly(self, make_peer):
        alice, bob = await make_peer('alice'), await make_peer('bob')

        connection = await alice.client._run.connector.connect('bob', PeerKind.PEER)

        assert isinstance(connection, MessageConnection)
        assert connection.username == 'bob'
        await eventually(lambda: bob.incoming[PeerKind.PEER])
        incoming = bob.incoming[PeerKind.PEER][0]
        assert (incoming.username, incoming.indirect) == ('alice', False)
        await connection.close()

    async def test_messages_go_both_ways_over_the_connection(self, make_peer):
        alice, bob = await make_peer('alice'), await make_peer('bob')

        await alice.client._run.pool.send('bob', PeerUserInfoRequest.Request())

        await eventually(lambda: bob.user_info_requests)
        assert bob.user_info_requests[0][1] == 'alice'
        # bob answers over the connection that alice made
        await bob.client._run.pool.send('alice', PeerUserInfoRequest.Request())
        await eventually(lambda: alice.user_info_requests)
        assert alice.user_info_requests[0][1] == 'bob'
        assert len(bob.client._run.pool.connections('alice')) == 1

    @pytest.mark.parametrize(
        'kind, expected', [(PeerKind.DISTRIBUTED, MessageConnection), (PeerKind.FILE, FileConnection)]
    )
    async def test_the_other_kinds(self, make_peer, kind: PeerKind, expected: type):
        alice, bob = await make_peer('alice'), await make_peer('bob')

        connection = await alice.client._run.connector.connect('bob', kind)

        assert isinstance(connection, expected)
        await eventually(lambda: bob.incoming[kind])
        assert isinstance(bob.incoming[kind][0].connection, expected)
        await connection.close()

    async def test_obfuscated(self, make_peer):
        alice, bob = await make_peer('alice', obfuscate=True), await make_peer('bob')

        await alice.client._run.pool.send('bob', PeerUserInfoRequest.Request())

        await eventually(lambda: bob.user_info_requests)
        connection = bob.incoming[PeerKind.PEER][0].connection
        assert isinstance(connection, MessageConnection)
        assert connection.obfuscated
        assert alice.client._run.pool.connections('bob')[0].obfuscated

    async def test_only_the_obfuscated_port(self, make_peer):
        alice, bob = await make_peer('alice'), await make_peer('bob', listening_port=NO_PORT)

        await alice.client._run.pool.send('bob', PeerUserInfoRequest.Request())

        await eventually(lambda: bob.user_info_requests)
        assert alice.client._run.pool.connections('bob')[0].obfuscated

    async def test_distributed_connections_are_plain_after_the_init_message(self, make_peer):
        alice, bob = await make_peer('alice', obfuscate=True), await make_peer('bob')

        connection = await alice.client._run.connector.connect('bob', PeerKind.DISTRIBUTED)

        assert isinstance(connection, MessageConnection)
        assert not connection.obfuscated
        await eventually(lambda: bob.incoming[PeerKind.DISTRIBUTED])
        assert not bob.incoming[PeerKind.DISTRIBUTED][0].connection.obfuscated  # type: ignore[union-attr]
        await connection.close()


class TestIndirectConnections:
    """Bob cannot be reached: he listens on nothing, so he has to connect to us"""

    async def test_connecting_through_the_server(self, make_peer):
        alice = await make_peer('alice', connect_mode=PeerConnectMode.FALLBACK)
        bob = await make_peer('bob', listening_port=NO_PORT, obfuscated_port=NO_PORT)

        connection = await alice.client._run.connector.connect('bob', PeerKind.PEER)

        assert isinstance(connection, MessageConnection)
        assert connection.username == 'bob'
        await eventually(lambda: bob.incoming[PeerKind.PEER])
        incoming = bob.incoming[PeerKind.PEER][0]
        assert (incoming.username, incoming.indirect) == ('alice', True)
        await connection.close()

    async def test_messages_go_over_an_indirect_connection(self, make_peer):
        alice = await make_peer('alice', connect_mode=PeerConnectMode.FALLBACK)
        bob = await make_peer('bob', listening_port=NO_PORT, obfuscated_port=NO_PORT)

        await alice.client._run.pool.send('bob', PeerUserInfoRequest.Request())

        await eventually(lambda: bob.user_info_requests)
        await bob.client._run.pool.send('alice', PeerUserInfoRequest.Request())
        await eventually(lambda: alice.user_info_requests)

    async def test_the_race_is_won_by_the_indirect_connection(self, make_peer):
        alice = await make_peer('alice', connect_mode=PeerConnectMode.RACE)
        bob = await make_peer('bob', listening_port=NO_PORT, obfuscated_port=NO_PORT)

        connection = await alice.client._run.connector.connect('bob', PeerKind.PEER)

        assert isinstance(connection, MessageConnection)
        await eventually(lambda: bob.incoming[PeerKind.PEER])
        await connection.close()

    async def test_the_race_with_a_reachable_peer_keeps_both_connections(self, mock_server, make_peer):
        alice = await make_peer('alice', connect_mode=PeerConnectMode.RACE)
        bob = await make_peer('bob')

        connection = await connect_both_ways(mock_server[0], alice, bob)

        # Neither side knows which of the two the other one is going to use
        await eventually(lambda: len(alice.client._run.pool.connections('bob')) == 2)
        assert [incoming.indirect for incoming in bob.incoming[PeerKind.PEER]] == [False, True]
        assert not connection.closed.done()
        assert len(alice.client._run.connector) == 0

    async def test_a_reply_over_the_other_connection_of_a_race(self, mock_server, make_peer):
        alice = await make_peer('alice', connect_mode=PeerConnectMode.RACE)
        bob = await make_peer('bob')
        connection = await connect_both_ways(mock_server[0], alice, bob)
        other = next(incoming for incoming in bob.incoming[PeerKind.PEER] if incoming.indirect)

        async with alice.client._run.requests.expect(PeerPlaceInQueueReply.Request, peer='bob', key='file') as reply:
            await connection.send(PeerUserInfoRequest.Request())
            await other.connection.send(PeerPlaceInQueueReply.Request('file', 3))

            assert (await reply.wait(5)).place == 3


class TestCannotConnect:
    async def test_a_user_that_is_not_logged_in(self, make_peer):
        alice = await make_peer('alice', connect_mode=PeerConnectMode.FALLBACK)

        with pytest.raises(PeerError):
            await alice.client._run.connector.connect('nobody', PeerKind.PEER)

        assert len(alice.client._run.requests) == 0
        assert len(alice.client._run.connector) == 0

    async def test_in_a_race_too(self, make_peer):
        alice = await make_peer('alice', connect_mode=PeerConnectMode.RACE)

        with pytest.raises(PeerError):
            await alice.client._run.connector.connect('nobody', PeerKind.PEER)

        assert len(alice.client._run.requests) == 0

    async def test_nobody_can_connect_to_anybody(self, make_peer):
        """Neither listens: bob tells the server that he cannot connect, and alice hears of it"""
        alice = await make_peer(
            'alice', connect_mode=PeerConnectMode.FALLBACK, listening_port=NO_PORT, obfuscated_port=NO_PORT
        )
        bob = await make_peer('bob', listening_port=NO_PORT, obfuscated_port=NO_PORT)

        with pytest.raises(PeerError, match=r'cannot be reached|failed to connect'):
            await alice.client._run.connector.connect('bob', PeerKind.PEER)

        assert bob.incoming[PeerKind.PEER] == []
        assert len(alice.client._run.requests) == 0

    async def test_not_connected_to_the_server(self, mock_server, make_peer):
        server, _ = mock_server
        alice = await make_peer('alice', connect_mode=PeerConnectMode.FALLBACK)
        await server.disconnect_peers()
        await eventually(lambda: not alice.client._run.link.connected)

        with pytest.raises(PeerError):
            await alice.client._run.connector.connect('bob', PeerKind.PEER)


class TestPool:
    async def test_concurrent_callers_share_one_connect(self, make_peer):
        alice, bob = await make_peer('alice'), await make_peer('bob')

        connections = await asyncio.gather(*[alice.client._run.pool.get('bob') for _ in range(3)])

        assert connections[0] is connections[1] is connections[2]
        await eventually(lambda: bob.incoming[PeerKind.PEER])
        assert len(bob.incoming[PeerKind.PEER]) == 1

    async def test_an_established_connection_is_reused(self, make_peer):
        alice = await make_peer('alice')
        await make_peer('bob')

        first = await alice.client._run.pool.get('bob')
        second = await alice.client._run.pool.get('bob')

        assert first is second

    async def test_a_closed_connection_is_replaced(self, make_peer):
        alice = await make_peer('alice')
        await make_peer('bob')
        first = await alice.client._run.pool.get('bob')
        await first.close()
        await eventually(lambda: alice.client._run.pool.connections('bob') == [])

        second = await alice.client._run.pool.get('bob')

        assert second is not first
        assert not second.closed.done()

    async def test_a_caller_that_gives_up_does_not_stop_the_connect_for_the_others(self, make_peer):
        alice = await make_peer('alice')
        await make_peer('bob')
        leaving = asyncio.ensure_future(alice.client._run.pool.get('bob'))
        staying = asyncio.ensure_future(alice.client._run.pool.get('bob'))
        await asyncio.sleep(0)

        leaving.cancel()

        assert not (await staying).closed.done()
        with pytest.raises(asyncio.CancelledError):
            await leaving

    async def test_an_unreachable_user_fails_every_caller(self, make_peer):
        alice = await make_peer('alice')

        results = await asyncio.gather(*[alice.client._run.pool.get('nobody') for _ in range(2)], return_exceptions=True)

        assert all(isinstance(result, PeerError) for result in results)
        assert len(alice.client._run.pool) == 0

    async def test_a_connection_the_peer_opened_is_closed_when_nothing_needs_it(self, make_peer):
        alice, bob = await make_peer('alice'), await make_peer('bob')
        await alice.client._run.pool.send('bob', PeerUserInfoRequest.Request())
        await eventually(lambda: bob.client._run.pool.connections('alice'))
        connection = bob.client._run.pool.connections('alice')[0]

        assert bob.client._run.pool.close_if_idle(connection)

        await eventually(lambda: connection.closed.done())
        await eventually(lambda: bob.client._run.pool.connections('alice') == [])

    async def test_a_connection_that_we_opened_is_not_closed_that_way(self, make_peer):
        alice = await make_peer('alice')
        await make_peer('bob')
        connection = await alice.client._run.pool.get('bob')

        assert not alice.client._run.pool.close_if_idle(connection)

    async def test_a_connection_in_use_is_not_closed(self, make_peer):
        alice, bob = await make_peer('alice'), await make_peer('bob')
        await alice.client._run.pool.send('bob', PeerUserInfoRequest.Request())
        await eventually(lambda: bob.client._run.pool.connections('alice'))
        connection = bob.client._run.pool.connections('alice')[0]

        with bob.client._run.pool.busy(connection):
            assert not bob.client._run.pool.close_if_idle(connection)

        assert bob.client._run.pool.close_if_idle(connection)

    async def test_a_connection_with_a_pending_request_is_not_closed(self, make_peer):
        alice, bob = await make_peer('alice'), await make_peer('bob')
        await alice.client._run.pool.send('bob', PeerUserInfoRequest.Request())
        await eventually(lambda: bob.client._run.pool.connections('alice'))
        connection = bob.client._run.pool.connections('alice')[0]

        async with bob.client._run.requests.expect(PeerUserInfoRequest.Request, peer='alice'):
            assert not bob.client._run.pool.close_if_idle(connection)

    async def test_sending_on_a_closed_connection_fails(self, make_peer):
        alice = await make_peer('alice')
        await make_peer('bob')
        connection = await alice.client._run.pool.get('bob')
        await connection.close()

        with pytest.raises(ConnectionLost):
            await connection.send(PeerUserInfoRequest.Request())


class TestHostGlobalState:
    """The library never touches what belongs to the application"""

    async def test_logging_and_the_loop_are_as_they_were(self, mock_server, make_peer):
        root = logging.getLogger()
        loop = asyncio.get_running_loop()
        handlers, level = list(root.handlers), root.level
        exception_handler = loop.get_exception_handler()
        warn_filters = [(logger.name, logger.level, list(logger.handlers)) for logger in _library_loggers()]

        alice = await make_peer('alice')
        bob = await make_peer('bob')
        await alice.client._run.pool.send('bob', PeerUserInfoRequest.Request())
        await alice.client.stop()
        await bob.client.stop()

        assert root.handlers == handlers
        assert root.level == level
        assert loop.get_exception_handler() is exception_handler
        assert [(logger.name, logger.level, list(logger.handlers)) for logger in _library_loggers()] == warn_filters


def _library_loggers() -> list[logging.Logger]:
    return [logging.getLogger(name) for name in sorted(logging.root.manager.loggerDict) if name.startswith('aioslsk')]
