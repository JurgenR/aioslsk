from aioslsk.constants import (
    MAX_MESSAGE_SIZE,
    MAX_SMALL_MESSAGE_SIZE,
    PEER_FIRST_MESSAGE_TIMEOUT,
    PEER_INIT_TIMEOUT,
    PEER_READ_TIMEOUT,
    SERVER_KEEPALIVE_COUNT,
    SERVER_KEEPALIVE_IDLE,
    SERVER_KEEPALIVE_INTERVAL,
)
from aioslsk.exceptions import (
    ConnectionFailedError,
    ConnectionReadError,
    ConnectionWriteError,
    MessageDeserializationError,
    MessageSerializationError,
)
from aioslsk.protocol.messages import (
    LeaveRoom,
    DistributedBranchLevel,
    MessageDataclass,
    PeerInit,
    PeerPlaceInQueueRequest,
)
from aioslsk.protocol.obfuscation import decode, encode
from aioslsk.network.connection import (
    Connection,
    CloseReason,
    ConnectionState,
    DataConnection,
    HEADER_SIZE_UNOBFUSCATED,
    ListeningConnection,
    PeerConnection,
    PeerConnectionState,
    PeerConnectionType,
    READ_CHUNK_SIZE,
    ServerConnection,
)
from aioslsk.network.network import Network

from asyncio import (
    Event,
    IncompleteReadError,
    StreamReader,
    TimeoutError,
    create_task,
    get_running_loop,
    sleep,
    start_server,
    timeout,
)
import socket
import pytest
from unittest.mock import AsyncMock, call, Mock, patch


@pytest.fixture
def network():
    nw = Mock()
    nw.set_state = AsyncMock()
    nw.connect = AsyncMock()
    nw.disconnect = AsyncMock()
    nw.on_state_changed = AsyncMock()
    nw.on_peer_accepted = AsyncMock()
    return nw


class ConcreteConnection(Connection):
    def disconnect(self, reason: CloseReason = CloseReason.UNKNOWN):
        pass


class ConcreteDataConnection(DataConnection):
    def deserialize_message(self, message_data: bytes) -> MessageDataclass:
        return LeaveRoom.Response('test_room')


class TestConnection:
    @pytest.mark.asyncio
    async def test_setState_setStateAndCallback(self, network: Network):
        connection = ConcreteConnection('1.2.3.4', 1234, network)
        connection.state = ConnectionState.CONNECTED

        await connection.set_state(ConnectionState.CLOSED, close_reason=CloseReason.EOF)

        assert ConnectionState.CLOSED == connection.state
        network.on_state_changed.assert_awaited_once_with(
            ConnectionState.CLOSED, connection, close_reason=CloseReason.EOF
        )


class TestDataConnection:
    # connect
    @pytest.mark.asyncio
    async def test_connectSuccessful_shouldSetState(self, network: Network):
        connection = ConcreteDataConnection('1.2.3.4', 1234, network)
        connection._start_reader_task = Mock()
        reader, writer = Mock(), Mock()
        with patch('asyncio.open_connection', return_value=(reader, writer)) as open_mock:
            await connection.connect()

        assert ConnectionState.CONNECTED == connection.state
        assert connection._reader is not None
        assert connection._writer is not None
        open_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connectUnsuccessful_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        connection = ConcreteDataConnection('1.2.3.4', 1234, network)
        connection.disconnect = AsyncMock()

        with patch('asyncio.open_connection', side_effect=OSError) as open_mock:
            with pytest.raises(ConnectionFailedError):
                await connection.connect()

        assert connection._reader is None
        assert connection._writer is None
        connection.disconnect.assert_awaited_once_with(CloseReason.CONNECT_FAILED)
        open_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connectTimeout_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        connection = ConcreteDataConnection('1.2.3.4', 1234, network)
        connection.disconnect = AsyncMock()

        with patch('asyncio.timeout', side_effect=TimeoutError):
            with pytest.raises(ConnectionFailedError):
                await connection.connect()

        assert connection._reader is None
        assert connection._writer is None
        connection.disconnect.assert_awaited_once_with(CloseReason.CONNECT_FAILED)

    # disconnect
    @pytest.mark.asyncio
    @pytest.mark.parametrize('state', [ConnectionState.CLOSED, ConnectionState.CLOSING])
    async def test_disconnect_alreadyDisconnected_shouldDoNothing(
        self,
        network,
        state: ConnectionState,
    ):

        connection = self._create_connection(network, state)
        connection.set_state = AsyncMock()

        await connection.disconnect(CloseReason.EOF)

        connection.set_state.assert_not_awaited()
        assert connection.state == state

    @pytest.mark.asyncio
    async def test_disconnect_shouldSetState(self, network: Network):
        connection = self._create_connection(network)
        connection.set_state = AsyncMock()
        connection._stop_reader_task = Mock()

        writer_mock = Mock()
        connection._writer = writer_mock
        connection._writer.close = Mock()
        connection._writer.wait_closed = AsyncMock()
        connection._writer.is_closing = Mock(return_value=False)

        await connection.disconnect(CloseReason.EOF)

        self._validate_disconnected(connection, writer_mock)

    @pytest.mark.asyncio
    async def test_disconnect_exception_shouldSetState(self, network: Network):
        connection = self._create_connection(network)
        connection.set_state = AsyncMock()
        connection._stop_reader_task = Mock()

        writer_mock = Mock()
        connection._writer = writer_mock
        connection._writer.close = Mock()
        connection._writer.wait_closed = AsyncMock(side_effect=OSError)
        connection._writer.is_closing = Mock(return_value=False)

        await connection.disconnect(CloseReason.EOF)

        self._validate_disconnected(connection, writer_mock)

    # receive_message
    @pytest.mark.asyncio
    async def test_receiveMessage_unobfuscatedConnection(
        self,
        network: Network,
    ):

        expected_message = LeaveRoom.Response('room').serialize()
        header, content = expected_message[:4], expected_message[4:]

        connection = self._create_connection(network)
        connection._reader = Mock()
        connection._reader.readexactly = AsyncMock(side_effect=(header, content))

        actual_message = await connection.receive_message()
        assert expected_message == actual_message

    @pytest.mark.asyncio
    async def test_receiveMessage_obfuscatedConnection(self, network: Network):
        expected_message = encode(LeaveRoom.Response('room').serialize(), key=bytes.fromhex('12345678'))
        header, content = expected_message[:8], expected_message[8:]

        connection = self._create_connection(network)
        connection.obfuscated = True
        connection._reader = Mock()
        connection._reader.readexactly = AsyncMock(side_effect=(header, content))

        actual_message = await connection.receive_message()
        assert expected_message == actual_message

    @pytest.mark.parametrize('obfuscated', [False, True])
    @pytest.mark.asyncio
    async def test_messageReaderLoop_shouldPassMessageWithoutObfuscation(self, network: Network, obfuscated: bool):
        network.on_message_received = AsyncMock()
        message = PeerInit.Request('user', 'P', 1)
        data = message.serialize()

        connection = self._create_connection(network)
        connection.obfuscated = obfuscated
        connection.receive_message = AsyncMock(side_effect=[encode(data) if obfuscated else data, None])
        connection.deserialize_message = Mock(return_value=message)

        await connection._message_reader_loop()

        connection.deserialize_message.assert_called_once_with(data)
        network.on_message_received.assert_awaited_once_with(message, connection, data)

    @pytest.mark.parametrize('size', [0, 1, READ_CHUNK_SIZE, READ_CHUNK_SIZE + 1, 3 * READ_CHUNK_SIZE])
    @pytest.mark.asyncio
    async def test_receiveMessage_shouldReadAllChunks(self, network: Network, size: int):
        data = size.to_bytes(4, 'little') + bytes(i % 251 for i in range(size))

        connection = self._create_connection(network)
        connection._reader = StreamReader()
        connection._reader.feed_data(data + b'next message')

        assert await connection.receive_message() == data
        assert await connection._reader.read(100) == b'next message'

    @pytest.mark.asyncio
    async def test_receiveMessage_eofAfterChunk_shouldDisconnectAndRaise(self, network: Network):
        connection = self._create_connection(network)
        connection.disconnect = AsyncMock()
        connection._reader = StreamReader()
        connection._reader.feed_data((2 * READ_CHUNK_SIZE).to_bytes(4, 'little') + bytes(READ_CHUNK_SIZE))
        connection._reader.feed_eof()

        with pytest.raises(ConnectionReadError):
            await connection.receive_message()

        connection.disconnect.assert_awaited_once_with(CloseReason.READ_ERROR)

    @pytest.mark.asyncio
    async def test_receiveMessage_receivingChunks_shouldExtendTimeout(self, network: Network):
        connection = self._create_connection(network)
        connection.read_timeout = 0.4
        connection._reader = StreamReader()
        connection._reader.feed_data((4 * READ_CHUNK_SIZE).to_bytes(4, 'little'))

        # Takes longer in total than the timeout
        task = create_task(connection.receive_message())
        for _ in range(4):
            await sleep(0.15)
            connection._reader.feed_data(bytes(READ_CHUNK_SIZE))

        message = await task
        assert message is not None
        assert len(message) == 4 + 4 * READ_CHUNK_SIZE

    @pytest.mark.asyncio
    async def test_extendReadTimeout_shouldNotAccumulate(self, network: Network):
        connection = self._create_connection(network)
        connection.read_timeout = 60

        async with timeout(60) as connection._read_timeout_object:
            for _ in range(10):
                connection._extend_read_timeout()

            deadline = connection._read_timeout_object.when()
            assert deadline is not None
            # Do not subtract, the result can be slightly larger due to rounding
            now = get_running_loop().time()
            assert now < deadline <= now + 60

    @pytest.mark.asyncio
    async def test_extendReadTimeout_shouldNotShorten(self, network: Network):
        connection = self._create_connection(network)
        connection.read_timeout = 60

        async with timeout(180) as connection._read_timeout_object:
            deadline = connection._read_timeout_object.when()
            connection._extend_read_timeout()
            assert connection._read_timeout_object.when() == deadline

    @pytest.mark.asyncio
    async def test_receiveMessage_exception_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        connection = self._create_connection(network)
        connection._reader = Mock()
        connection._reader.readexactly = AsyncMock(side_effect=OSError)
        connection.disconnect = AsyncMock()

        with pytest.raises(ConnectionReadError):
            await connection.receive_message()

        connection.disconnect.assert_awaited_once_with(CloseReason.READ_ERROR)

    @pytest.mark.asyncio
    async def test_receiveMessage_timeoutException_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        connection = self._create_connection(network)
        connection._reader = Mock()
        connection.disconnect = AsyncMock()

        with patch('asyncio.timeout', side_effect=TimeoutError):
            with pytest.raises(ConnectionReadError):
                await connection.receive_message()

        connection.disconnect.assert_awaited_once_with(CloseReason.TIMEOUT)

    @pytest.mark.asyncio
    async def test_receiveMessage_incompleteReadException_eof_shouldDisconnect(
        self,
        network: Network,
    ):

        connection = self._create_connection(network)
        connection._reader = Mock()
        connection._reader.readexactly = AsyncMock(side_effect=IncompleteReadError('', None))
        connection.disconnect = AsyncMock()

        await connection.receive_message()

        connection.disconnect.assert_awaited_once_with(CloseReason.EOF)

    @pytest.mark.asyncio
    async def test_receiveMessage_incompleteReadException_notEof_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        connection = self._create_connection(network)
        connection._reader = Mock()
        connection._reader.readexactly = AsyncMock(side_effect=IncompleteReadError(bytes.fromhex('11'), None))
        connection.disconnect = AsyncMock()

        with pytest.raises(ConnectionReadError):
            await connection.receive_message()

        connection.disconnect.assert_awaited_once_with(CloseReason.READ_ERROR)

    # send_message
    @pytest.mark.asyncio
    async def test_sendMessage_unobfuscatedConnection(self, network: Network):
        expected_message = LeaveRoom.Response('room').serialize()

        connection = self._create_connection(network)
        connection._writer = Mock()
        connection._writer.write = Mock()
        connection._writer.drain = AsyncMock()

        await connection.send_message(expected_message)
        connection._writer.write.assert_called_once_with(expected_message)
        connection._writer.drain.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sendMessage_obfuscatedConnection(self, network: Network):
        expected_message = LeaveRoom.Response('room').serialize()
        enc_message = encode(expected_message, key=bytes.fromhex('11223344'))

        connection = self._create_connection(network)
        connection.obfuscated = True
        connection._writer = Mock()
        connection._writer.write = Mock()
        connection._writer.drain = AsyncMock()

        with patch('aioslsk.protocol.obfuscation.encode', return_value=enc_message) as encode_func:
            await connection.send_message(expected_message)

        encode_func.assert_called_once_with(expected_message)
        connection._writer.write.assert_called_once_with(enc_message)
        connection._writer.drain.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sendMessage_exception_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        expected_message = LeaveRoom.Response('room').serialize()

        connection = self._create_connection(network)
        connection._writer = Mock()
        connection._writer.write = Mock()
        connection._writer.drain = AsyncMock(side_effect=OSError)
        connection.disconnect = AsyncMock()

        with pytest.raises(ConnectionWriteError):
            await connection.send_message(expected_message)

        connection._writer.drain.assert_awaited_once()
        connection.disconnect.assert_awaited_once_with(CloseReason.WRITE_ERROR)

    @pytest.mark.asyncio
    async def test_sendMessage_timeoutException_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        expected_message = LeaveRoom.Response('room').serialize()

        connection = self._create_connection(network)
        connection._writer = Mock()
        connection._writer.write = Mock()
        connection._writer.drain = AsyncMock()
        connection.disconnect = AsyncMock()

        with patch('asyncio.timeout', side_effect=TimeoutError):
            with pytest.raises(ConnectionWriteError):
                await connection.send_message(expected_message)

        connection.disconnect.assert_awaited_once_with(CloseReason.TIMEOUT)

    # helpers
    def _create_connection(
        self,
        network,
        state: ConnectionState = ConnectionState.CONNECTED,
    ) -> DataConnection:

        connection = ConcreteDataConnection('1.2.3.4', 1234, network)
        connection.state = state
        return connection

    def _validate_disconnected(
        self,
        connection: DataConnection,
        writer_mock: Mock,
    ):

        writer_mock.close.assert_called_once()
        writer_mock.wait_closed.assert_awaited_once()
        assert connection._writer is None
        assert connection._reader is None
        assert 2 == connection.set_state.call_count
        connection.set_state.assert_has_awaits(
            [
                call(ConnectionState.CLOSING, close_reason=CloseReason.EOF),
                call(ConnectionState.CLOSED, close_reason=CloseReason.EOF),
            ]
        )
        assert connection._reader_task == None


class TestServerConnection:
    @pytest.mark.asyncio
    async def test_connect_shouldEnableKeepalive(self, network: Network):
        server = await start_server(lambda reader, writer: writer.close(), '127.0.0.1', 0)
        connection = ServerConnection('127.0.0.1', server.sockets[0].getsockname()[1], network)

        async with server:
            await connection.connect()
            assert connection._writer is not None
            sock = connection._writer.get_extra_info('socket')

            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
            for name, value in (
                ('TCP_KEEPIDLE', SERVER_KEEPALIVE_IDLE),
                ('TCP_KEEPINTVL', SERVER_KEEPALIVE_INTERVAL),
                ('TCP_KEEPCNT', SERVER_KEEPALIVE_COUNT),
            ):
                if hasattr(socket, name):
                    assert sock.getsockopt(socket.IPPROTO_TCP, getattr(socket, name)) == value

            await connection.disconnect()

    @pytest.mark.asyncio
    async def test_receiveMessage_shouldNotHaveTimeout(self, network: Network):
        message = LeaveRoom.Response('room').serialize()
        connection = ServerConnection('1.2.3.4', 1234, network)
        connection.state = ConnectionState.CONNECTED
        connection._writer = Mock(drain=AsyncMock())
        connection._reader = StreamReader()

        task = create_task(connection.receive_message())
        await sleep(0)
        assert connection._read_timeout_object is None

        # Sending a message should not start a timeout either
        await connection.send_message(b'message')
        assert connection._read_timeout_object is None

        connection._reader.feed_data(message)
        assert await task == message


class TestPeerConnection:
    def test_createPeerConnection_verifyInitialState(self, network: Network):
        ip, port = '1.2.3.4', 1234
        conn = PeerConnection(hostname=ip, port=port, network=network)
        assert conn.state == ConnectionState.UNINITIALIZED
        assert conn.connection_state == PeerConnectionState.AWAITING_INIT

    async def _start_reader(self, network: Network, typ: str = PeerConnectionType.PEER) -> PeerConnection:
        network.on_message_received = AsyncMock()
        connection = self._create_connection(network)
        connection.obfuscated = False
        connection.connection_type = typ
        connection._reader = StreamReader()
        connection._writer = Mock(drain=AsyncMock())
        connection.set_connection_state(PeerConnectionState.ESTABLISHED)
        await sleep(0.01)

        return connection

    def _assert_time_left(self, connection: PeerConnection, expected: float):
        time_left = connection._read_timeout_object.when() - get_running_loop().time()
        assert time_left == pytest.approx(expected, abs=1)

    @pytest.mark.parametrize(
        'typ,expected',
        [
            (PeerConnectionType.PEER, PEER_FIRST_MESSAGE_TIMEOUT),
            (PeerConnectionType.DISTRIBUTED, PEER_READ_TIMEOUT),
        ],
    )
    @pytest.mark.asyncio
    async def test_firstMessageTimeout(self, network: Network, typ: str, expected: float):
        connection = await self._start_reader(network, typ)

        self._assert_time_left(connection, expected)
        connection.stop_reader_task()

    @pytest.mark.asyncio
    async def test_initTimeout(self, network: Network):
        connection = self._create_connection(network)
        connection._reader = StreamReader()
        task = create_task(connection.receive_message())
        await sleep(0.01)

        self._assert_time_left(connection, PEER_INIT_TIMEOUT)

        # The initialization message is not the first message
        connection._reader.feed_data(PeerInit.Request('user', 'P', 1).serialize())
        await task
        connection.connection_state = PeerConnectionState.ESTABLISHED
        assert connection._get_read_timeout() == PEER_FIRST_MESSAGE_TIMEOUT

    @pytest.mark.asyncio
    async def test_firstMessageTimeout_sendMessageBeforeReading_shouldUseReadTimeout(self, network: Network):
        connection = self._create_connection(network)
        connection._reader = StreamReader()
        connection._writer = Mock(drain=AsyncMock())
        await connection.send_message(PeerInit.Request('user', 'P', 1))
        connection.set_connection_state(PeerConnectionState.ESTABLISHED)

        # The reader task has not started reading yet
        assert connection._read_timeout_object is None
        await connection.send_message(PeerPlaceInQueueRequest.Request('myfile.mp3'))
        await sleep(0.01)

        self._assert_time_left(connection, PEER_READ_TIMEOUT)
        connection.stop_reader_task()

    @pytest.mark.asyncio
    async def test_firstMessageTimeout_sendMessage_shouldUseReadTimeout(self, network: Network):
        connection = await self._start_reader(network)

        await connection.send_message(PeerPlaceInQueueRequest.Request('myfile.mp3'))

        self._assert_time_left(connection, PEER_READ_TIMEOUT)
        connection.stop_reader_task()

    @pytest.mark.asyncio
    async def test_firstMessageTimeout_sendingMessage_shouldUseReadTimeout(self, network: Network):
        """The timeout is extended before the message is completely sent"""
        connection = await self._start_reader(network)
        is_sent = Event()
        connection._writer.drain = is_sent.wait

        task = create_task(connection.send_message(PeerPlaceInQueueRequest.Request('myfile.mp3')))
        await sleep(0.01)

        assert not task.done()
        self._assert_time_left(connection, PEER_READ_TIMEOUT)

        is_sent.set()
        await task
        connection.stop_reader_task()

    @pytest.mark.asyncio
    async def test_firstMessageTimeout_receivingMessage_shouldUseReadTimeout(self, network: Network):
        """The timeout is extended before the message is completely received"""
        connection = await self._start_reader(network)
        data = PeerPlaceInQueueRequest.Request('myfile.mp3').serialize()

        connection._reader.feed_data(data[:HEADER_SIZE_UNOBFUSCATED])
        await sleep(0.01)

        network.on_message_received.assert_not_awaited()
        self._assert_time_left(connection, PEER_READ_TIMEOUT)

        connection._reader.feed_data(data[HEADER_SIZE_UNOBFUSCATED:])
        await sleep(0.01)

        network.on_message_received.assert_awaited_once()
        connection.stop_reader_task()

    @pytest.mark.asyncio
    async def test_initTimeout_receivingMessage_shouldNotExtend(self, network: Network):
        connection = self._create_connection(network)
        connection.obfuscated = False
        connection._reader = StreamReader()
        data = PeerInit.Request('user', 'P', 1).serialize()
        task = create_task(connection.receive_message())

        connection._reader.feed_data(data[:HEADER_SIZE_UNOBFUSCATED])
        await sleep(0.01)

        self._assert_time_left(connection, PEER_INIT_TIMEOUT)
        connection._reader.feed_data(data[HEADER_SIZE_UNOBFUSCATED:])
        assert await task == data

    @pytest.mark.asyncio
    async def test_firstMessageTimeout_receiveMessage_shouldUseReadTimeout(self, network: Network):
        connection = await self._start_reader(network)

        connection._reader.feed_data(PeerPlaceInQueueRequest.Request('myfile.mp3').serialize())
        await sleep(0.01)

        network.on_message_received.assert_awaited_once()
        self._assert_time_left(connection, PEER_READ_TIMEOUT)
        connection.stop_reader_task()

    @pytest.mark.parametrize(
        "peer_state,peer_type,message",
        [
            (PeerConnectionState.AWAITING_INIT, PeerConnectionType.PEER, PeerInit.Request('user', 'P', 1)),
            (PeerConnectionState.ESTABLISHED, PeerConnectionType.PEER, PeerPlaceInQueueRequest.Request('myfile.mp3')),
            (PeerConnectionState.ESTABLISHED, PeerConnectionType.DISTRIBUTED, DistributedBranchLevel.Request(1)),
        ],
    )
    def test_deserializeMessage_shouldReturnMessage(
        self,
        network,
        peer_state: PeerConnectionState,
        peer_type: PeerConnectionType,
        message: MessageDataclass,
    ):

        conn = self._create_connection(network)
        conn.connection_state = peer_state
        conn.connection_type = peer_type

        actual_message = conn.deserialize_message(message.serialize())
        assert message == actual_message

    def test_decodeMessageData_nonObfuscated_shouldReturnMessage(
        self,
        network: Network,
    ):

        conn = self._create_connection(network)
        conn.connection_state = PeerConnectionState.AWAITING_INIT
        conn.obfuscated = False

        message_obj = PeerInit.Request('user', 'P', 1)
        data = message_obj.serialize()

        assert message_obj == conn.decode_message_data(data)

    def test_decodeMessageData_obfuscated_shouldReturnMessage(
        self,
        network: Network,
    ):

        conn = self._create_connection(network)
        conn.connection_state = PeerConnectionState.AWAITING_INIT
        conn.obfuscated = True

        message_obj = PeerInit.Request('user', 'P', 1)
        data = encode(message_obj.serialize())

        assert message_obj == conn.decode_message_data(data)

    def test_decodeMessageData_error_shouldRaise(self, network: Network):
        conn = self._create_connection(network)
        conn.connection_state = PeerConnectionState.AWAITING_INIT
        conn.obfuscated = False

        message_obj = PeerInit.Request('user', 'P', 1)
        data = message_obj.serialize()

        with pytest.raises(MessageDeserializationError):
            conn.decode_message_data(data[1:])

    @pytest.mark.parametrize('obfuscated', [False, True])
    @pytest.mark.parametrize(
        "peer_state,peer_type,max_size",
        [
            (PeerConnectionState.AWAITING_INIT, PeerConnectionType.PEER, MAX_SMALL_MESSAGE_SIZE),
            (PeerConnectionState.ESTABLISHED, PeerConnectionType.DISTRIBUTED, MAX_SMALL_MESSAGE_SIZE),
            (PeerConnectionState.ESTABLISHED, PeerConnectionType.PEER, MAX_MESSAGE_SIZE),
        ],
    )
    @pytest.mark.asyncio
    async def test_receiveMessage_maxSize(
        self,
        network: Network,
        peer_state: PeerConnectionState,
        peer_type: PeerConnectionType,
        max_size: int,
        obfuscated: bool,
        monkeypatch: pytest.MonkeyPatch,
    ):
        def create_header(size: int) -> bytes:
            header = size.to_bytes(4, 'little')
            return encode(header) if obfuscated else header

        conn = self._create_connection(network)
        conn.connection_state = peer_state
        conn.connection_type = peer_type
        conn.obfuscated = obfuscated
        conn.disconnect = AsyncMock()
        conn._reader = Mock()

        # Exactly the maximum size is allowed
        monkeypatch.setattr('aioslsk.network.connection.READ_CHUNK_SIZE', max_size)
        header = create_header(max_size)
        conn._reader.readexactly = AsyncMock(side_effect=(header, b'content'))
        assert await conn.receive_message() == header + b'content'
        conn.disconnect.assert_not_awaited()

        # The contents should not be read if the message is too large
        conn._reader.readexactly = AsyncMock(side_effect=(create_header(max_size + 1), b'content'))
        with pytest.raises(ConnectionReadError):
            await conn.receive_message()

        conn._reader.readexactly.assert_awaited_once()
        conn.disconnect.assert_awaited_once_with(CloseReason.READ_ERROR)

    def test_encodeMessageData_nonObfuscated_shouldReturnBytes(
        self,
        network: Network,
    ):

        conn = self._create_connection(network)
        conn.connection_state = PeerConnectionState.AWAITING_INIT
        conn.obfuscated = False

        message_obj = PeerInit.Request('user', 'P', 1)
        data = message_obj.serialize()

        assert data == conn.encode_message_data(message_obj)

    def test_encodeMessageData_obfuscated_shouldReturnBytes(
        self,
        network: Network,
    ):

        conn = self._create_connection(network)
        conn.connection_state = PeerConnectionState.AWAITING_INIT
        conn.obfuscated = True

        message_obj = PeerInit.Request('user', 'P', 1)
        data = encode(message_obj.serialize())

        assert data == decode(conn.encode_message_data(data))

    def test_encodeMessageData_error_shouldRaise(self, network: Network):
        conn = self._create_connection(network)
        conn.connection_state = PeerConnectionState.AWAITING_INIT
        conn.obfuscated = False

        message_obj = PeerInit.Request('user', 'P', 2**32 + 1)

        with pytest.raises(MessageSerializationError):
            conn.encode_message_data(message_obj)

    # receive_data
    @pytest.mark.asyncio
    async def test_receiveData(self, network: Network):
        expected_data = bytes.fromhex('aabbccdd')
        to_read = 8

        connection = self._create_connection(network)
        connection._reader = Mock()
        connection._reader.read = AsyncMock(return_value=expected_data)

        actual_data = await connection.receive_data(to_read)
        assert expected_data == actual_data
        connection._reader.read.assert_awaited_once_with(to_read)

    @pytest.mark.asyncio
    async def test_receiveData_eof_shouldDisconnect(self, network: Network):
        to_read = 8

        connection = self._create_connection(network)
        connection._reader = Mock()
        connection._reader.read = AsyncMock(return_value=bytes())
        connection.disconnect = AsyncMock()

        actual_data = await connection.receive_data(to_read)
        assert actual_data is None
        connection._reader.read.assert_awaited_once_with(to_read)
        connection.disconnect.assert_awaited_once_with(CloseReason.EOF)

    @pytest.mark.asyncio
    async def test_receiveData_exception_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        to_read = 8

        connection = self._create_connection(network)
        connection._reader = Mock()
        connection._reader.read = AsyncMock(side_effect=OSError)
        connection.disconnect = AsyncMock()

        with pytest.raises(ConnectionReadError):
            await connection.receive_data(to_read)

        connection._reader.read.assert_awaited_once_with(to_read)
        connection.disconnect.assert_awaited_once_with(CloseReason.READ_ERROR)

    @pytest.mark.asyncio
    async def test_receiveData_timeoutException_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        to_read = 8

        connection = self._create_connection(network)
        connection._reader = Mock()
        connection._reader.read = AsyncMock(side_effect=OSError)
        connection.disconnect = AsyncMock()

        with patch('asyncio.timeout', side_effect=TimeoutError):
            with pytest.raises(ConnectionReadError):
                await connection.receive_data(to_read)

        connection.disconnect.assert_awaited_once_with(CloseReason.TIMEOUT)

    # receive_file
    @pytest.mark.asyncio
    @pytest.mark.parametrize('callback', [None, Mock()])
    async def test_receiveFile(self, network: Network, callback):
        data = bytes.fromhex('AABBCCDDEEFF1122')
        split_data = (data[0:2], data[2:4], data[4:6], data[6:8])
        # Mock rate limiter
        network._download_rate_limiter = Mock()
        network._download_rate_limiter.take_tokens = AsyncMock(return_value=2)

        # Mock receiving connection
        connection = self._create_connection(network)
        connection.receive_data = AsyncMock(side_effect=split_data)

        # Mock target file handle
        file_handle = Mock()
        file_handle.write = AsyncMock()

        await connection.receive_file(file_handle, len(data), callback=callback)

        expected_calls = [call(data_part) for data_part in split_data]
        file_handle.write.assert_has_awaits(expected_calls)
        if callback:
            callback.assert_has_calls(expected_calls)

    # send_data
    @pytest.mark.asyncio
    async def test_sendData(self, network: Network):
        expected_data = bytes.fromhex('aabbccdd')

        connection = self._create_connection(network)
        connection._writer = Mock()
        connection._writer.write = Mock()
        connection._writer.drain = AsyncMock()

        await connection.send_data(expected_data)
        connection._writer.write.assert_called_once_with(expected_data)
        connection._writer.drain.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sendData_exception_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        expected_data = bytes.fromhex('aabbccdd')

        connection = self._create_connection(network)
        connection._writer = Mock()
        connection._writer.write = Mock(side_effect=OSError)
        connection.disconnect = AsyncMock()

        with pytest.raises(ConnectionWriteError):
            await connection.send_data(expected_data)

        connection.disconnect.assert_awaited_once_with(CloseReason.WRITE_ERROR)

    @pytest.mark.asyncio
    async def test_sendData_timeoutException_shouldDisconnectAndRaise(
        self,
        network: Network,
    ):

        expected_data = bytes.fromhex('aabbccdd')

        connection = self._create_connection(network)
        connection._writer = Mock()
        connection.disconnect = AsyncMock()

        with patch('asyncio.timeout', side_effect=TimeoutError):
            with pytest.raises(ConnectionWriteError):
                await connection.send_data(expected_data)

        connection.disconnect.assert_awaited_once_with(CloseReason.TIMEOUT)

    # helpers
    def _create_connection(
        self,
        network: Network,
        state: ConnectionState = ConnectionState.CONNECTED,
    ) -> PeerConnection:

        ip, port = '1.2.3.4', 1234
        connection = PeerConnection(hostname=ip, port=port, network=network)
        connection.state = state
        connection.download_rate_limiter = network._download_rate_limiter
        return connection


class TestListeningConnection:
    @pytest.mark.asyncio
    async def test_connect(self, network: Network):
        connection = self._create_connection(network)
        connection.set_state = AsyncMock()
        server = Mock()

        with patch('asyncio.start_server', return_value=server) as start_server:
            await connection.connect()

        start_server.assert_awaited_once()
        assert 2 == connection.set_state.call_count
        connection.set_state.assert_has_awaits([call(ConnectionState.CONNECTING), call(ConnectionState.CONNECTED)])

    @pytest.mark.asyncio
    async def test_disconnect_shouldSetState(self, network: Network):
        connection = self._create_connection(network)
        connection.set_state = AsyncMock()

        server_mock = Mock()
        connection._server = server_mock
        connection._server.close = Mock()
        connection._server.wait_closed = AsyncMock()
        connection._server.is_serving = Mock(return_value=True)

        await connection.disconnect(CloseReason.REQUESTED)

        self._validate_disconnected(connection, server_mock)

    @pytest.mark.asyncio
    async def test_disconnect_exception_shouldSetState(self, network: Network):
        connection = self._create_connection(network)
        connection.set_state = AsyncMock()

        server_mock = Mock()
        connection._server = server_mock
        connection._server.close = Mock()
        connection._server.wait_closed = AsyncMock(side_effect=OSError)
        connection._server.is_serving = Mock(return_value=True)

        await connection.disconnect(CloseReason.REQUESTED)

        self._validate_disconnected(connection, server_mock)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('obfuscated', [(True,), (False,)])
    async def test_accept(self, network, obfuscated):
        connection = self._create_connection(network)
        peer_ip, peer_port = ('1.2.3.4', 1234)
        connection.obfuscated = obfuscated

        reader, writer = Mock(), Mock()
        writer.get_extra_info = Mock(return_value=(peer_ip, peer_port))

        await connection.accept(reader, writer)

        connection.network.on_peer_accepted.assert_awaited_once()
        peer_connection = connection.network.on_peer_accepted.call_args.args[0]
        assert peer_ip == peer_connection.hostname
        assert peer_port == peer_connection.port
        assert peer_connection.incoming is True
        assert PeerConnectionType.PEER == peer_connection.connection_type
        assert peer_connection.obfuscated is obfuscated

    def _validate_disconnected(
        self,
        connection: ListeningConnection,
        server_mock: Mock,
    ):

        server_mock.close.assert_called_once()
        server_mock.wait_closed.assert_awaited_once()
        assert connection._server is None
        assert 2 == connection.set_state.call_count
        connection.set_state.assert_has_awaits(
            [
                call(ConnectionState.CLOSING, close_reason=CloseReason.REQUESTED),
                call(ConnectionState.CLOSED, close_reason=CloseReason.REQUESTED),
            ]
        )

    def _create_connection(
        self,
        network,
        state: ConnectionState = ConnectionState.CONNECTED,
    ) -> ListeningConnection:

        ip, port = '0.0.0.0', 10000
        connection = ListeningConnection(hostname=ip, port=port, network=network)
        connection.state = state
        return connection
