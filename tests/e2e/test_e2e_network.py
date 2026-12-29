from aioslsk.client import SoulSeekClient
from aioslsk.commands import PeerGetUserInfoCommand
from aioslsk.events import PeerInitializedEvent
from aioslsk.network.connection import PeerConnection, PeerConnectionType, PeerConnectionState
from aioslsk.network.network import PeerConnectMode
from aioslsk.protocol.messages import PeerUserInfoReply, PeerUserInfoRequest
from .mock.server import MockServer
from .fixtures import mock_server, client_1, client_2
from .utils import (
    wait_for_peer_connection,
    wait_until_clients_initialized,
)
import asyncio
import pytest
from unittest.mock import AsyncMock


class TestNetwork:
    @pytest.mark.parametrize(
        'connect_mode',
        [
            (PeerConnectMode.FALLBACK),
            (PeerConnectMode.RACE),
        ],
    )
    @pytest.mark.asyncio
    async def test_create_peer_connection_direct(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        client_2: SoulSeekClient,
        connect_mode: PeerConnectMode,
    ):

        client_1_callback = AsyncMock()
        client_2_callback = AsyncMock()
        client_1.events.register(PeerInitializedEvent, client_1_callback)
        client_2.events.register(PeerInitializedEvent, client_2_callback)

        client_1.settings.network.peer.connect_mode = connect_mode
        client_2.settings.network.peer.connect_mode = connect_mode

        await wait_until_clients_initialized(mock_server, amount=2)
        await client_1.network.disconnect_listening_ports()

        username_1 = client_1.session.user.name
        username_2 = client_2.session.user.name

        connection_1 = await client_1.network.create_peer_connection(username=username_2, typ=PeerConnectionType.PEER)

        assert connection_1.connection_state == PeerConnectionState.ESTABLISHED
        assert connection_1.connection_type == PeerConnectionType.PEER
        assert connection_1.incoming is False
        assert connection_1.username == username_2

        # Internally this will wait will use get_active_peer_connections which
        # will only return connections with state ESTABLISHED
        connection_2 = await wait_for_peer_connection(client_2, username=username_1, typ=PeerConnectionType.PEER)

        assert connection_2.connection_state == PeerConnectionState.ESTABLISHED
        assert connection_2.connection_type == PeerConnectionType.PEER
        assert connection_2.incoming is True
        assert connection_2.username == username_1

        client_1_callback.assert_called_once()
        client_2_callback.assert_called_once()

    @pytest.mark.parametrize(
        'connect_mode',
        [
            (PeerConnectMode.FALLBACK),
            (PeerConnectMode.RACE),
        ],
    )
    @pytest.mark.asyncio
    async def test_create_peer_connection_indirect(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        client_2: SoulSeekClient,
        connect_mode: PeerConnectMode,
    ):

        client_1_callback = AsyncMock()
        client_2_callback = AsyncMock()
        client_1.events.register(PeerInitializedEvent, client_1_callback)
        client_2.events.register(PeerInitializedEvent, client_2_callback)

        client_1.settings.network.peer.connect_mode = connect_mode
        client_2.settings.network.peer.connect_mode = connect_mode

        await wait_until_clients_initialized(mock_server, amount=2)
        await client_2.network.disconnect_listening_ports()

        username_1 = client_1.session.user.name
        username_2 = client_2.session.user.name

        connection_1 = await client_1.network.create_peer_connection(username=username_2, typ=PeerConnectionType.PEER)

        assert connection_1.connection_state == PeerConnectionState.ESTABLISHED
        assert connection_1.connection_type == PeerConnectionType.PEER
        assert connection_1.incoming is True
        assert connection_1.username == username_2

        # Internally this will wait will use get_active_peer_connections which
        # will only return connections with state ESTABLISHED
        connection_2 = await wait_for_peer_connection(client_2, username=username_1, typ=PeerConnectionType.PEER)

        assert connection_2.connection_state == PeerConnectionState.ESTABLISHED
        assert connection_2.connection_type == PeerConnectionType.PEER
        assert connection_2.incoming is False
        assert connection_2.username == username_1

        client_1_callback.assert_called_once()
        client_2_callback.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_peer_connection_race_reply_on_late_connection(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        client_2: SoulSeekClient,
    ):
        """The peer makes the indirect connection after the direct connection
        was made and uses it to send the reply
        """
        client_1.settings.network.peer.connect_mode = PeerConnectMode.RACE
        await wait_until_clients_initialized(mock_server, amount=2)

        username_1 = client_1.session.user.name
        username_2 = client_2.session.user.name

        request_received = asyncio.Event()
        connect_to_peer = client_2.network._handle_connect_to_peer

        async def on_user_info_request(message, connection):
            request_received.set()

        async def connect_and_reply(message):
            await request_received.wait()
            await connect_to_peer(message)

            connections = client_2.network.get_active_peer_connections(username_1, PeerConnectionType.PEER)
            late_connection = next(connection for connection in connections if not connection.incoming)
            await late_connection.send_message(
                PeerUserInfoReply.Request(
                    description='late', has_picture=False, upload_slots=1, queue_size=0, has_slots_free=True
                )
            )

        client_2.peers._MESSAGE_MAP[PeerUserInfoRequest.Request] = on_user_info_request
        client_2.network._handle_connect_to_peer = connect_and_reply

        user_info = await client_1(PeerGetUserInfoCommand(username_2), response=True, timeout=5)

        assert user_info.description == 'late'

    @pytest.mark.asyncio
    async def test_create_peer_connection_race_close_unused_connection(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        client_2: SoulSeekClient,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """The additional connection is closed when it is not used, the first
        connection is kept
        """
        monkeypatch.setattr(
            PeerConnection,
            '_get_read_timeout',
            lambda connection: connection.read_timeout if connection._has_exchanged_messages else 0.5,
        )
        client_1.settings.network.peer.connect_mode = PeerConnectMode.RACE
        await wait_until_clients_initialized(mock_server, amount=2)

        username_2 = client_2.session.user.name
        direct_connected = asyncio.Event()
        connect_to_peer = client_2.network._handle_connect_to_peer

        async def connect_late(message):
            await direct_connected.wait()
            await connect_to_peer(message)

        client_2.network._handle_connect_to_peer = connect_late

        connection = await client_1.network.create_peer_connection(username_2, PeerConnectionType.PEER)
        await connection.send_message(PeerUserInfoRequest.Request())
        direct_connected.set()

        async def wait_for_amount(amount: int):
            async with asyncio.timeout(5):
                while len(client_1.network.get_active_peer_connections(username_2, PeerConnectionType.PEER)) != amount:
                    await asyncio.sleep(0.01)

        await wait_for_amount(2)
        await wait_for_amount(1)

        assert client_1.network.get_active_peer_connections(username_2, PeerConnectionType.PEER) == [connection]
        assert client_1.network._create_peer_connection_tasks == []
