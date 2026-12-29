import asyncio
import pytest
from unittest.mock import AsyncMock, Mock
from typing import Optional

from aioslsk.events import EventBus, PeerInitializedEvent
from aioslsk.exceptions import ConnectionFailedError, ListeningConnectionFailedError
from aioslsk.network.connection import CloseReason, PeerConnectionState, PeerConnectionType
from aioslsk.network.network import ListeningConnectionErrorMode, Network, PeerFuture
from aioslsk.protocol.messages import PeerPierceFirewall
from aioslsk.settings import Settings


DEFAULT_SETTINGS = {
    'credentials': {'username': 'user0', 'password': 'pw'},
    'network': {
        'server': {'hostname': 'server.slsk.org', 'port': 2234},
        'listening': {'error_mode': 'all', 'port': 10000, 'obfuscated_port': 10001},
        'peer': {'obfuscate': False},
        'limits': {'upload_speed_kbps': 0, 'download_speed_kbps': 0},
    },
    'debug': {'ip_overrides': {}},
}


class TestNetworkManager:
    def _create_network(self, settings: Optional[Settings] = None) -> Network:
        sett = settings or Settings(**DEFAULT_SETTINGS)
        network = Network(sett, EventBus())
        network.server_connection = Mock()

        return network

    @pytest.mark.parametrize(
        'clear_port,obfuscated_port,prefer_obfuscated,expected',
        [
            # No ports should raise an error before the method is ever called
            (1, 0, False, (1, False)),
            (1, 0, True, (1, False)),
            (0, 2, False, (2, True)),
            (0, 2, True, (2, True)),
            (1, 2, False, (1, False)),
            (1, 2, True, (2, True)),
        ],
    )
    def test_selectPort(
        self,
        clear_port: int,
        obfuscated_port: int,
        prefer_obfuscated: bool,
        expected: tuple[int, bool],
    ):

        network = self._create_network()
        network._settings.network.peer.obfuscate = prefer_obfuscated
        actual = network.select_port(clear_port, obfuscated_port)
        assert expected == actual

    @pytest.mark.asyncio
    async def test_connectListeningPorts(self):
        network = self._create_network()
        network.listening_connections[0].connect = AsyncMock()
        network.listening_connections[1].connect = AsyncMock()

        await network.connect_listening_ports()
        network.listening_connections[0].connect.assert_awaited_once()
        network.listening_connections[1].connect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connectListeningPorts_onePort(self):
        settings = Settings(**DEFAULT_SETTINGS)
        settings.network.listening.obfuscated_port = 0
        network = self._create_network(settings)

        network.listening_connections[0].connect = AsyncMock()
        assert network.listening_connections[1] is None

        await network.connect_listening_ports()
        network.listening_connections[0].connect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connectListeningPorts_errorModeAll(self):
        settings = Settings(**DEFAULT_SETTINGS)
        settings.network.listening.error_mode = ListeningConnectionErrorMode.ALL
        network = self._create_network(settings)
        network.listening_connections[0].disconnect = AsyncMock()
        network.listening_connections[1].disconnect = AsyncMock()

        network.listening_connections[0].connect = AsyncMock(side_effect=ConnectionFailedError)
        network.listening_connections[1].connect = AsyncMock(side_effect=ConnectionFailedError)

        await self.verify_error_and_disconnect(network)

    @pytest.mark.asyncio
    async def test_connectListeningPorts_errorModeAny(self):
        settings = Settings(**DEFAULT_SETTINGS)
        settings.network.listening.error_mode = ListeningConnectionErrorMode.ANY
        network = self._create_network(settings)

        network.listening_connections[0].connect = AsyncMock()
        network.listening_connections[1].connect = AsyncMock(side_effect=ConnectionFailedError)
        network.listening_connections[0].disconnect = AsyncMock()
        network.listening_connections[1].disconnect = AsyncMock()

        await self.verify_error_and_disconnect(network)

    @pytest.mark.asyncio
    async def test_connectListeningPorts_errorModeClear(self):
        settings = Settings(**DEFAULT_SETTINGS)
        settings.network.listening.error_mode = ListeningConnectionErrorMode.CLEAR
        network = self._create_network(settings)

        network.listening_connections[0].connect = AsyncMock(side_effect=ConnectionFailedError)
        network.listening_connections[1].connect = AsyncMock()
        network.listening_connections[0].disconnect = AsyncMock()
        network.listening_connections[1].disconnect = AsyncMock()

        await self.verify_error_and_disconnect(network)

    async def verify_error_and_disconnect(self, network: Network):
        with pytest.raises(ListeningConnectionFailedError):
            await network.connect_listening_ports()

        network.listening_connections[0].disconnect.assert_awaited_once()
        network.listening_connections[1].disconnect.assert_awaited_once()

    def _create_pierce_connection(self, ticket: int) -> Mock:
        connection = Mock(hostname='1.2.3.4', port=1234, username=None)
        connection.receive_message_object = AsyncMock(return_value=PeerPierceFirewall.Request(ticket))
        connection.disconnect = AsyncMock()
        return connection

    async def _race_direct_first(self, network: Network, typ: str) -> tuple[int, Mock]:
        """Performs a race in which only the direct connection succeeds"""
        network.server_connection.send_message = AsyncMock()
        direct_connection = Mock()

        async def connect(*args, **kwargs):
            # Wait for the indirect connection to be requested
            await asyncio.sleep(0.01)
            return direct_connection

        network._make_direct_connection = connect
        ticket = 100

        assert await network._create_peer_connection_race(ticket, 'user1', typ) is direct_connection
        assert network._expected_connection_futures == {}

        return ticket, direct_connection

    @pytest.mark.asyncio
    async def test_race_lateIndirectConnection_shouldKeepPeerConnection(self):
        network = self._create_network()
        listener = AsyncMock()
        network._event_bus.register(PeerInitializedEvent, listener)

        ticket, _ = await self._race_direct_first(network, PeerConnectionType.PEER)
        connection = self._create_pierce_connection(ticket)
        await network.on_peer_accepted(connection)

        connection.disconnect.assert_not_awaited()
        connection.set_connection_state.assert_called_once_with(PeerConnectionState.ESTABLISHED)
        assert connection.username == 'user1'
        assert connection.connection_type == PeerConnectionType.PEER
        listener.assert_awaited_once()

        # Ticket can only be used once
        second_connection = self._create_pierce_connection(ticket)
        await network.on_peer_accepted(second_connection)
        second_connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)

    @pytest.mark.parametrize('typ', [PeerConnectionType.FILE, PeerConnectionType.DISTRIBUTED])
    @pytest.mark.asyncio
    async def test_race_lateIndirectConnection_otherTypes_shouldDisconnect(self, typ: str):
        network = self._create_network()

        ticket, _ = await self._race_direct_first(network, typ)
        connection = self._create_pierce_connection(ticket)
        await network.on_peer_accepted(connection)

        connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)

    @pytest.mark.asyncio
    async def test_race_lateIndirectConnection_expired_shouldDisconnect(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr('aioslsk.network.network.PEER_LATE_CONNECT_TIMEOUT', 0)
        network = self._create_network()

        ticket, _ = await self._race_direct_first(network, PeerConnectionType.PEER)
        connection = self._create_pierce_connection(ticket)
        await network.on_peer_accepted(connection)

        connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)
        assert network._late_connection_tickets == {}

    @pytest.mark.asyncio
    async def test_addLateConnectionTicket_shouldRemoveExpired(self):
        network = self._create_network()
        network._late_connection_tickets = {1: ('user1', 0.0)}

        network._add_late_connection_ticket(2, 'user2')

        assert list(network._late_connection_tickets) == [2]

    @pytest.mark.parametrize(
        'typ,should_disconnect',
        [
            (PeerConnectionType.PEER, False),
            (PeerConnectionType.FILE, True),
            (PeerConnectionType.DISTRIBUTED, True),
        ],
    )
    @pytest.mark.asyncio
    async def test_race_bothSucceed(self, typ: str, should_disconnect: bool):
        """Both connections are made in the same iteration of the event loop"""
        network = self._create_network()
        connections = [Mock(disconnect=AsyncMock()), Mock(disconnect=AsyncMock())]
        network._make_direct_connection = AsyncMock(return_value=connections[0])
        network._make_indirect_connection = AsyncMock(return_value=connections[1])

        connection = await network._create_peer_connection_race(100, 'user1', typ)

        assert connection in connections
        connection.disconnect.assert_not_awaited()
        connections.remove(connection)
        assert connections[0].disconnect.await_count == int(should_disconnect)

    @pytest.mark.parametrize(
        'typ,should_disconnect',
        [
            (PeerConnectionType.PEER, False),
            (PeerConnectionType.FILE, True),
        ],
    )
    @pytest.mark.asyncio
    async def test_onPeerAccepted_cancelledDuringEvent(self, typ: str, should_disconnect: bool):
        """The direct connection succeeds while the indirect connection is being
        initialized
        """
        network = self._create_network()
        future = PeerFuture(100, 'user1', typ)
        network._expected_connection_futures[100] = future

        async def cancel_future(event):
            future.cancel()

        network._event_bus.register(PeerInitializedEvent, cancel_future)
        connection = self._create_pierce_connection(100)
        await network.on_peer_accepted(connection)

        assert connection.disconnect.await_count == int(should_disconnect)
