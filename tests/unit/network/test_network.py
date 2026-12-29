import asyncio
import pytest
from unittest.mock import AsyncMock, Mock, patch
from typing import Optional

from aioslsk.events import EventBus, PeerInitializedEvent
from aioslsk.exceptions import (
    ConnectionFailedError,
    ConnectionWriteError,
    ListeningConnectionFailedError,
    PeerConnectionError,
)
from aioslsk.network.connection import (
    CloseReason,
    PeerConnection,
    PeerConnectionState,
    PeerConnectionType,
    ServerConnection,
)
from aioslsk.network.network import ListeningConnectionErrorMode, Network, PeerConnectMode, PeerFuture
from aioslsk.protocol.messages import CannotConnect, ConnectToPeer, GetPeerAddress, PeerPierceFirewall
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

    async def _race_direct_first(self, network: Network, typ: str) -> int:
        """Performs a race in which the direct connection succeeds first

        :return: ticket of the indirect connection
        """
        network.server_connection.send_message = AsyncMock()
        direct_connection = Mock()

        async def connect(*args, **kwargs):
            # Wait for the indirect connection to be requested
            await asyncio.sleep(0.01)
            return direct_connection

        network._make_direct_connection = connect
        ticket = 100

        assert await network._create_peer_connection_race(ticket, 'user1', typ) is direct_connection

        return ticket

    async def _wait_for_connection_tasks(self, network: Network):
        async with asyncio.timeout(2):
            while network._create_peer_connection_tasks:
                await asyncio.sleep(0.001)

        assert network._expected_connection_futures == {}
        assert network._expected_response_futures == []

    @pytest.mark.asyncio
    async def test_race_lateIndirectConnection_shouldKeepPeerConnection(self):
        network = self._create_network()
        listener = AsyncMock()
        network._event_bus.register(PeerInitializedEvent, listener)

        ticket = await self._race_direct_first(network, PeerConnectionType.PEER)
        assert len(network._create_peer_connection_tasks) == 1

        connection = self._create_pierce_connection(ticket)
        await network.on_peer_accepted(connection)
        await self._wait_for_connection_tasks(network)

        connection.disconnect.assert_not_awaited()
        connection.set_connection_state.assert_called_once_with(PeerConnectionState.ESTABLISHED)
        assert connection.username == 'user1'
        assert connection.connection_type == PeerConnectionType.PEER
        listener.assert_awaited_once()

    @pytest.mark.parametrize('typ', [PeerConnectionType.FILE, PeerConnectionType.DISTRIBUTED])
    @pytest.mark.asyncio
    async def test_race_lateIndirectConnection_otherTypes_shouldDisconnect(self, typ: str):
        network = self._create_network()

        ticket = await self._race_direct_first(network, typ)
        assert network._create_peer_connection_tasks == []

        connection = self._create_pierce_connection(ticket)
        await network.on_peer_accepted(connection)

        connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)

    @pytest.mark.asyncio
    async def test_race_lateIndirectConnection_timeout_shouldDisconnect(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr('aioslsk.network.network.PEER_LATE_CONNECT_TIMEOUT', 0.01)
        network = self._create_network()

        ticket = await self._race_direct_first(network, PeerConnectionType.PEER)
        await self._wait_for_connection_tasks(network)

        connection = self._create_pierce_connection(ticket)
        await network.on_peer_accepted(connection)

        connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)

    @pytest.mark.asyncio
    async def test_race_lateIndirectConnection_cannotConnect(self):
        network = self._create_network()

        ticket = await self._race_direct_first(network, PeerConnectionType.PEER)
        network._expected_response_futures[0].set_result((Mock(), CannotConnect.Response(ticket)))

        await self._wait_for_connection_tasks(network)

    @pytest.mark.asyncio
    async def test_disconnect_shouldStopLateIndirectConnection(self):
        network = self._create_network()
        network.listening_connections = (None, None)
        network.server_connection.disconnect = AsyncMock()

        await self._race_direct_first(network, PeerConnectionType.PEER)
        task = network._create_peer_connection_tasks[0]

        await network.disconnect()

        assert task.cancelled()
        await self._wait_for_connection_tasks(network)

    @pytest.mark.asyncio
    async def test_disconnect_fromConnectionTask_shouldNotCancelItself(self):
        """An event listener disconnects the network. The listener is called
        from one of the tasks that is stopped when disconnecting
        """
        network = self._create_network()
        network.listening_connections = (None, None)
        network.server_connection.disconnect = AsyncMock()
        network._log_connections_task = Mock()
        network._upnp_task = Mock()

        async def connect_forever():
            await asyncio.Event().wait()

        connection = AsyncMock(connection_type=PeerConnectionType.PEER, set_connection_state=Mock())
        pending_connection = AsyncMock(connect=connect_forever)
        disconnected = asyncio.Event()

        async def disconnect_network(event: PeerInitializedEvent):
            await network.disconnect()
            # The other task should have been awaited
            assert pending_task.cancelled()
            disconnected.set()

        network._event_bus.register(PeerInitializedEvent, disconnect_network)

        with patch('aioslsk.network.network.PeerConnection', side_effect=[pending_connection, connection]):
            for username in ('pending', 'user1'):
                message = ConnectToPeer.Response(
                    username=username,
                    typ=PeerConnectionType.PEER,
                    ip='1.2.3.4',
                    port=1234,
                    ticket=1,
                    privileged=False,
                )
                await network._on_connect_to_peer(message, network.server_connection)

            pending_task, task = network._create_peer_connection_tasks
            async with asyncio.timeout(2):
                await asyncio.wait([task])

        assert disconnected.is_set()
        assert not task.cancelled()
        assert task.exception() is None
        connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)
        network.server_connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)
        network._log_connections_task.cancel.assert_called_once()
        network._upnp_task.cancel.assert_called_once()
        await self._wait_for_connection_tasks(network)

    @pytest.mark.asyncio
    async def test_onPeerAccepted_noInitMessage_shouldDisconnect(self):
        network = self._create_network()
        connection = PeerConnection('1.2.3.4', 1234, network, incoming=True, init_timeout=0.01)
        connection._reader = asyncio.StreamReader()
        connection.disconnect = AsyncMock()

        async with asyncio.timeout(2):
            await network.on_peer_accepted(connection)

        connection.disconnect.assert_awaited_once_with(CloseReason.TIMEOUT)

    @pytest.mark.asyncio
    async def test_onPeerAccepted_ticketShouldBeUsedOnce(self):
        """A second connection uses the ticket while the listeners are still
        being notified of the first
        """
        network = self._create_network()
        future = PeerFuture(100, 'user1', PeerConnectionType.PEER)
        network._expected_connection_futures[100] = future
        second_connection = self._create_pierce_connection(100)

        async def connect_again(event):
            await network.on_peer_accepted(second_connection)

        network._event_bus.register(PeerInitializedEvent, connect_again)
        connection = self._create_pierce_connection(100)
        await network.on_peer_accepted(connection)

        assert future.result() is connection
        connection.disconnect.assert_not_awaited()
        second_connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)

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

        assert connection is connections[0]
        connection.disconnect.assert_not_awaited()
        assert connections[1].disconnect.await_count == int(should_disconnect)

    @pytest.mark.asyncio
    async def test_onPeerAccepted_cancelledDuringEvent_shouldDisconnect(self):
        """The attempt is cancelled while the connection is being initialized"""
        network = self._create_network()
        future = PeerFuture(100, 'user1', PeerConnectionType.FILE)
        network._expected_connection_futures[100] = future

        async def cancel_future(event):
            future.cancel()

        network._event_bus.register(PeerInitializedEvent, cancel_future)
        connection = self._create_pierce_connection(100)
        await network.on_peer_accepted(connection)

        connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)

    def _create_network_with_attempts(self) -> tuple[Network, list[asyncio.Future]]:
        """Creates a network for which the connection attempts are completed by
        the test

        :return: network and a list to which a future is added for each attempt
        """
        network = self._create_network()
        attempts: list[asyncio.Future] = []

        async def create_peer_connection(username: str, typ: str):
            attempts.append(asyncio.get_running_loop().create_future())
            return await attempts[-1]

        network.create_peer_connection = create_peer_connection
        return network, attempts

    async def _get_connections(self, network: Network, *usernames: str) -> list[asyncio.Task]:
        """Starts getting a connection for each username at the same time"""
        tasks = [asyncio.create_task(network.get_peer_connection(username)) for username in usernames]
        await asyncio.sleep(0.01)
        return tasks

    @pytest.mark.asyncio
    async def test_getPeerConnection_sameUser_shouldShareAttempt(self):
        network, attempts = self._create_network_with_attempts()
        tasks = await self._get_connections(network, 'user1', 'user1', 'user1')
        assert len(attempts) == 1

        connection = Mock()
        attempts[0].set_result(connection)

        assert await asyncio.gather(*tasks) == [connection] * 3
        assert network._peer_connection_attempts == {}

    @pytest.mark.asyncio
    async def test_getPeerConnection_otherUser_shouldNotShareAttempt(self):
        network, attempts = self._create_network_with_attempts()
        tasks = await self._get_connections(network, 'user1', 'user2')
        assert len(attempts) == 2

        connections = [Mock(), Mock()]
        for attempt, connection in zip(attempts, connections, strict=True):
            attempt.set_result(connection)

        assert await asyncio.gather(*tasks) == connections

    @pytest.mark.asyncio
    async def test_getPeerConnection_attemptFailed_shouldRaiseForAll(self):
        network, attempts = self._create_network_with_attempts()
        tasks = await self._get_connections(network, 'user1', 'user1')
        assert len(attempts) == 1
        attempts[0].set_exception(PeerConnectionError())

        for task in tasks:
            with pytest.raises(PeerConnectionError):
                await task

        # The next call should make a new attempt
        (task,) = await self._get_connections(network, 'user1')
        assert len(attempts) == 2
        attempts[1].set_result(connection := Mock())
        assert await task is connection

    @pytest.mark.asyncio
    async def test_getPeerConnection_cancelOne_shouldNotCancelAttempt(self):
        network, attempts = self._create_network_with_attempts()
        # Cancel the call that started the attempt
        cancelled_task, task = await self._get_connections(network, 'user1', 'user1')
        assert len(attempts) == 1
        cancelled_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_task

        attempts[0].set_result(connection := Mock())
        assert await task is connection

    @pytest.mark.asyncio
    async def test_getPeerConnection_cancelAll_shouldCancelAttempt(self):
        network, attempts = self._create_network_with_attempts()
        tasks = await self._get_connections(network, 'user1', 'user1')
        assert len(attempts) == 1
        for task in tasks:
            task.cancel()

        # Called before the cancelled attempt has finished
        new_task = asyncio.create_task(network.get_peer_connection('user1'))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(result, asyncio.CancelledError) for result in results)

        await asyncio.sleep(0.01)
        attempts[-1].set_result(connection := Mock())
        assert await new_task is connection
        assert network._peer_connection_attempts == {}

    @pytest.mark.asyncio
    async def test_getPeerConnection_cancelLast_shouldCancelAttempt(self):
        network, attempts = self._create_network_with_attempts()
        (task,) = await self._get_connections(network, 'user1')
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert attempts[0].cancelled()
        assert network._peer_connection_attempts == {}

    @pytest.mark.asyncio
    async def test_getPeerConnection_otherType_shouldNotShareAttempt(self):
        network, attempts = self._create_network_with_attempts()
        types = (PeerConnectionType.PEER, PeerConnectionType.DISTRIBUTED)
        tasks = [asyncio.create_task(network.get_peer_connection('user1', typ)) for typ in types]
        await asyncio.sleep(0.01)
        assert len(attempts) == 2

        connections = [Mock(), Mock()]
        for attempt, connection in zip(attempts, connections, strict=True):
            attempt.set_result(connection)

        assert await asyncio.gather(*tasks) == connections

    def _create_disconnectable_network(self, connect_mode: PeerConnectMode) -> Network:
        network = self._create_network()
        network._settings.network.peer.connect_mode = connect_mode
        network.listening_connections = (None, None)
        network.server_connection.send_message = AsyncMock()
        network.server_connection.disconnect = AsyncMock()
        network._get_peer_address = AsyncMock(return_value=('1.2.3.4', 1234, 0))
        network._log_connections_task = Mock()
        network._upnp_task = Mock()
        return network

    @pytest.mark.asyncio
    @pytest.mark.parametrize('connect_mode', list(PeerConnectMode))
    async def test_disconnect_shouldStopSharedAttempt(self, connect_mode: PeerConnectMode):
        network = self._create_disconnectable_network(connect_mode)

        async def connect_forever():
            await asyncio.Event().wait()

        with patch('aioslsk.network.network.PeerConnection', return_value=AsyncMock(connect=connect_forever)):
            tasks = await self._get_connections(network, 'user1', 'user1')
            attempt_task = network._peer_connection_attempts['user1', PeerConnectionType.PEER].task

            async with asyncio.timeout(2):
                await network.disconnect()
                assert attempt_task.cancelled()

                for task in tasks:
                    with pytest.raises(PeerConnectionError):
                        await task

        assert network._peer_connection_attempts == {}
        assert network._direct_connection_parents == {}
        await self._wait_for_connection_tasks(network)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('connect_mode', list(PeerConnectMode))
    async def test_disconnect_fromSharedAttempt_shouldNotCancelItself(self, connect_mode: PeerConnectMode):
        """An event listener called by an attempt disconnects the network. Only
        the attempts for other users should be cancelled
        """
        network = self._create_disconnectable_network(connect_mode)

        async def connect_forever():
            await asyncio.Event().wait()

        connection = AsyncMock(connection_type=PeerConnectionType.PEER, set_connection_state=Mock())
        pending_connection = AsyncMock(connect=connect_forever)
        disconnected = asyncio.Event()

        async def disconnect_network(event: PeerInitializedEvent):
            await network.disconnect()
            disconnected.set()

        network._event_bus.register(PeerInitializedEvent, disconnect_network)

        with patch('aioslsk.network.network.PeerConnection', side_effect=[pending_connection, connection]):
            async with asyncio.timeout(2):
                (pending_task,) = await self._get_connections(network, 'pending')
                assert await network.get_peer_connection('user1') is connection

                assert disconnected.is_set()
                with pytest.raises(PeerConnectionError):
                    await pending_task

        connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)
        assert network._peer_connection_attempts == {}
        assert network._direct_connection_parents == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize('connect_mode', list(PeerConnectMode))
    async def test_getPeerConnection_noAddressReturned_shouldRaise(
        self, monkeypatch: pytest.MonkeyPatch, connect_mode: PeerConnectMode
    ):
        """The server does not respond, for example because the connection with
        the server was lost
        """
        monkeypatch.setattr('aioslsk.network.network.PEER_ADDRESS_TIMEOUT', 0.01)
        monkeypatch.setattr('aioslsk.network.network.PEER_INDIRECT_CONNECT_TIMEOUT', 0.01)
        network = self._create_network()
        network._settings.network.peer.connect_mode = connect_mode
        network.server_connection.send_message = AsyncMock()

        async with asyncio.timeout(2):
            with pytest.raises(PeerConnectionError):
                await network.get_peer_connection('user1')

        assert network._peer_connection_attempts == {}
        await self._wait_for_connection_tasks(network)

    @pytest.mark.asyncio
    async def test_getPeerAddress_responseBeforeSendReturns(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr('aioslsk.network.network.PEER_ADDRESS_TIMEOUT', 0.05)
        network = self._create_network()
        network.server_connection = Mock(spec=ServerConnection)

        async def respond(message):
            response = GetPeerAddress.Response(
                message.username, ip='1.2.3.4', port=1234, obfuscated_port_amount=1, obfuscated_port=1235
            )
            await network.on_message_received(response, network.server_connection)

        network.server_connection.send_message = respond

        assert await network._get_peer_address('user1') == ('1.2.3.4', 1234, 1235)
        await asyncio.sleep(0)
        assert network._expected_response_futures == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize('failure', ['send', 'timeout', 'cancel'])
    async def test_getPeerAddress_failure_shouldRemoveFuture(self, monkeypatch: pytest.MonkeyPatch, failure: str):
        monkeypatch.setattr('aioslsk.network.network.PEER_ADDRESS_TIMEOUT', 0.01 if failure == 'timeout' else 5)
        network = self._create_network()
        network.server_connection.send_message = AsyncMock(
            side_effect=ConnectionWriteError() if failure == 'send' else None
        )
        expected = {
            'send': ConnectionWriteError,
            'timeout': PeerConnectionError,
            'cancel': asyncio.CancelledError,
        }[failure]

        task = asyncio.create_task(network._get_peer_address('user1'))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        if failure == 'cancel':
            task.cancel()

        with pytest.raises(expected):
            await task

        await asyncio.sleep(0)
        assert network._expected_response_futures == []
