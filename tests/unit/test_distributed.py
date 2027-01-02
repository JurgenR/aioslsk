from aioslsk.constants import DEFAULT_PARENT_MIN_SPEED, PARENT_SEARCH_TIMEOUT
from aioslsk.distributed import DistributedNetwork, DistributedPeer
from aioslsk.events import (
    EventBus,
    MessageReceivedEvent,
    PeerInitializedEvent,
    ConnectionStateChangedEvent,
)
from aioslsk.network.connection import (
    CloseReason,
    ConnectionState,
    PeerConnection,
    ServerConnection,
)
from aioslsk.protocol.messages import (
    AcceptChildren,
    BranchLevel,
    BranchRoot,
    ChildDepth,
    DistributedAliveInterval,
    DistributedBranchLevel,
    DistributedBranchRoot,
    DistributedChildDepth,
    DistributedMessage,
    DistributedSearchRequest,
    DistributedServerSearchRequest,
    EmbeddedDistributedMessage,
    GetUserStats,
    MinParentsInCache,
    ParentInactivityTimeout,
    ParentMinSpeed,
    ParentSpeedRatio,
    PotentialParents,
    ResetDistributed,
    ToggleParentSearch,
)
from aioslsk.protocol.primitives import UserStats, PotentialParent
from aioslsk.settings import Settings
from aioslsk.session import Session
from aioslsk.user.model import User

import asyncio
import pytest
import time
from typing import Optional
from unittest.mock import AsyncMock, Mock, call


DEFAULT_USERNAME = 'user1'
DEFAULT_SETTINGS = {'credentials': {'username': DEFAULT_USERNAME, 'password': 'Test1234'}}
APPLICATION_MESSAGES = [
    # Same contents as a search request
    bytes.fromhex('0330000000050000007573657230010000000100000061'),
    # Cannot be a search request
    bytes.fromhex('0330000000fffee9'),
    # No contents
    bytes.fromhex('0330000000'),
]
SEARCH = DistributedSearchRequest.Request(code=0x31, username='user0', ticket=1, query='Query')


@pytest.fixture
def distributed_network() -> DistributedNetwork:
    event_bus = EventBus()
    network = AsyncMock()
    network.server = AsyncMock()

    manager = DistributedNetwork(Settings(**DEFAULT_SETTINGS), event_bus, network)
    manager._session = Session(
        user=User(name=DEFAULT_USERNAME), ip_address='1.1.1.1', greeting='', client_version=100, minor_version=10
    )

    return manager


async def add_potential_parent(distributed_network: DistributedNetwork, username: str) -> PeerConnection:
    connection = PeerConnection(
        hostname='1.2.3.4', port=1234, network=AsyncMock(), username=username, connection_type='D'
    )
    connection.disconnect = AsyncMock()
    connection.queue_messages = Mock()
    if not isinstance(distributed_network._network.peer_connections, list):
        distributed_network._network.peer_connections = []

    distributed_network._network.peer_connections.append(connection)
    await distributed_network._event_bus.emit(PeerInitializedEvent(connection, requested=True))
    return connection


async def receive(distributed_network: DistributedNetwork, connection: PeerConnection, *messages):
    for message in messages:
        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=message, connection=connection, raw_message=message.serialize())
        )


async def receive_raw(
    distributed_network: DistributedNetwork, connection: PeerConnection, content: bytes, packed: bool = False
):
    if packed:
        content = bytes.fromhex('5d000000') + content

    raw_message = len(content).to_bytes(4, 'little') + content
    await distributed_network._event_bus.emit(
        MessageReceivedEvent(
            message=DistributedMessage.deserialize_request(raw_message),
            connection=connection,
            raw_message=raw_message,
        )
    )


async def connect_child(distributed_network: DistributedNetwork, username: str) -> AsyncMock:
    connection = AsyncMock(spec=PeerConnection)
    connection.username = username
    connection.connection_type = 'D'

    async def disconnect(reason: CloseReason):
        await close(distributed_network, connection)

    connection.disconnect.side_effect = disconnect
    await distributed_network._event_bus.emit(PeerInitializedEvent(connection=connection, requested=False))
    return connection


async def close(distributed_network: DistributedNetwork, connection: PeerConnection):
    await distributed_network._event_bus.emit(
        ConnectionStateChangedEvent(connection=connection, state=ConnectionState.CLOSED)
    )


async def receive_embedded_search(distributed_network: DistributedNetwork):
    message = EmbeddedDistributedMessage.Response(SEARCH.serialize()[4:])
    await distributed_network._event_bus.emit(
        MessageReceivedEvent(message=message, connection=Mock(spec=ServerConnection))
    )


def create_get_user_stats_response(speed: int) -> GetUserStats.Response:
    return GetUserStats.Response(
        username=DEFAULT_USERNAME,
        user_stats=UserStats(avg_speed=speed, uploads=10, shared_file_count=1000, shared_folder_count=100),
    )


class TestDistributedNetwork:
    @pytest.mark.asyncio
    async def test_receiveParentInactivityTimeout_shouldSetValue(
        self,
        distributed_network: DistributedNetwork,
    ):

        value = 10
        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=ParentInactivityTimeout.Response(value), connection=None)
        )
        assert distributed_network.parent_inactivity_timeout == value

    @pytest.mark.asyncio
    async def test_receiveMinParentsInCache_shouldSetValue(
        self,
        distributed_network: DistributedNetwork,
    ):

        value = 10
        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=MinParentsInCache.Response(value), connection=None)
        )
        assert distributed_network.min_parents_in_cache == value

    @pytest.mark.asyncio
    async def test_receiveDistributedAliveInterval_shouldSetValue(
        self,
        distributed_network: DistributedNetwork,
    ):

        value = 10
        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=DistributedAliveInterval.Response(value), connection=None)
        )
        assert distributed_network.distributed_alive_interval == value

    @pytest.mark.asyncio
    async def test_receiveParentSpeedValues_shouldSendGetUserStats(
        self,
        distributed_network: DistributedNetwork,
    ):

        min_speed, speed_ratio = 10, 50
        server = AsyncMock()
        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=ParentMinSpeed.Response(min_speed), connection=server)
        )

        assert distributed_network.parent_min_speed == min_speed
        assert distributed_network.parent_speed_ratio is None
        distributed_network._network.send_server_messages.assert_not_awaited()

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=ParentSpeedRatio.Response(speed_ratio), connection=server)
        )

        assert distributed_network.parent_min_speed == min_speed
        assert distributed_network.parent_speed_ratio == speed_ratio
        distributed_network._network.send_server_messages.assert_awaited_once_with(
            GetUserStats.Request(DEFAULT_USERNAME)
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'speed,accept_children,max_children',
        [
            (DEFAULT_PARENT_MIN_SPEED * 1024 - 1, False, 0),
            (DEFAULT_PARENT_MIN_SPEED * 1024 + 1, False, 0),
            (DEFAULT_PARENT_MIN_SPEED * 1024 + (5 * 1024), True, 1),
        ],
    )
    async def test_receiveGetUserStats_noServerSpeedValues_shouldUseDefaults(
        self,
        distributed_network: DistributedNetwork,
        speed: int,
        accept_children: bool,
        max_children: int,
    ):

        distributed_network._accept_children = accept_children
        distributed_network._max_children = max_children

        server = AsyncMock()
        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=create_get_user_stats_response(speed), connection=server)
        )

        assert distributed_network._accept_children is accept_children
        assert distributed_network._max_children == max_children
        distributed_network._network.send_server_messages.assert_awaited_once_with(
            AcceptChildren.Request(accept_children)
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'min_speed,ratio,speed,expected_accept,expected_max',
        [
            (1, 50, 1023, False, 0),
            (1, 50, 1024, False, 0),
            (1, 50, 20480, True, 4),
            (1, 30, 20480, True, 6),
        ],
    )
    async def test_receiveGetUserStats_withServerSpeedValues_shouldCalculateChildren(
        self,
        distributed_network: DistributedNetwork,
        min_speed: int,
        ratio: int,
        speed: int,
        expected_accept: bool,
        expected_max: int,
    ):

        distributed_network.parent_min_speed = min_speed
        distributed_network.parent_speed_ratio = ratio

        server = AsyncMock()
        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=create_get_user_stats_response(speed), connection=server)
        )

        assert distributed_network._accept_children is expected_accept
        assert distributed_network._max_children == expected_max
        distributed_network._network.send_server_messages.assert_awaited_once_with(
            AcceptChildren.Request(expected_accept)
        )

    @pytest.mark.asyncio
    async def test_newChild_maxChildrenReached_shouldDisconnect(
        self,
        distributed_network: DistributedNetwork,
    ):

        distributed_network.parent_min_speed = 1
        distributed_network.parent_speed_ratio = 50
        distributed_network._max_children = 1
        distributed_network._accept_children = True

        parent = DistributedPeer(username='user0', connection=AsyncMock(), branch_level=0, branch_root='user0')

        child = DistributedPeer(username='user2', connection=AsyncMock(), branch_level=2, branch_root='user0')
        distributed_network.parent = parent
        distributed_network.children = [child]
        distributed_network.distributed_peers = [parent, child]

        new_child_connection = AsyncMock()
        new_child_connection.username = 'user02'
        new_child_connection.connection_type = 'D'

        await distributed_network._event_bus.emit(
            PeerInitializedEvent(connection=new_child_connection, requested=False)
        )
        new_child_connection.disconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_newChild_notAcceptingChildren_shouldDisconnect(
        self,
        distributed_network: DistributedNetwork,
    ):

        distributed_network.parent_min_speed = 1
        distributed_network.parent_speed_ratio = 50
        distributed_network._max_children = 0
        distributed_network._accept_children = False

        parent = DistributedPeer(username='user0', connection=AsyncMock(), branch_level=0, branch_root='user0')
        distributed_network.parent = parent
        distributed_network.distributed_peers = [parent]

        new_child_connection = AsyncMock()
        new_child_connection.username = 'user02'
        new_child_connection.connection_type = 'D'

        await distributed_network._event_bus.emit(
            PeerInitializedEvent(connection=new_child_connection, requested=False)
        )
        new_child_connection.disconnect.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('max_children', [1, 5])
    async def test_newConnectionFromChild_shouldKeepBothConnections(
        self, distributed_network: DistributedNetwork, max_children: int
    ):
        """Should also be kept if there is no room for more children"""
        distributed_network._max_children = max_children
        distributed_network._accept_children = max_children > 1
        network = distributed_network._network

        first = await connect_child(distributed_network, 'child')
        await receive(distributed_network, first, DistributedChildDepth.Request(2))
        network.send_server_messages.reset_mock()

        second = await connect_child(distributed_network, 'child')

        first.disconnect.assert_not_awaited()
        second.disconnect.assert_not_awaited()
        assert second.send_message.await_args_list == [
            call(DistributedBranchLevel.Request(0)),
            call(DistributedBranchRoot.Request(DEFAULT_USERNAME)),
        ]
        assert [child.connection for child in distributed_network.children] == [second]
        # The amount of children and the depth are still the same
        network.send_server_messages.assert_not_awaited()
        assert distributed_network._get_advertised_child_depth() == 3

        # Searches and new values are only sent once
        await receive_embedded_search(distributed_network)
        first.queue_messages.assert_not_called()
        second.queue_messages.assert_called_once_with(SEARCH.serialize())

        second.queue_messages.reset_mock()
        await distributed_network._notify_children_of_branch_values()
        first.queue_messages.assert_not_called()
        second.queue_messages.assert_called_once_with(
            DistributedBranchLevel.Request(0), DistributedBranchRoot.Request(DEFAULT_USERNAME)
        )

        other = await connect_child(distributed_network, 'other')
        assert other.disconnect.await_count == (1 if max_children == 1 else 0)
        assert len(distributed_network.children) == (1 if max_children == 1 else 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('closed', [0, 1])
    async def test_childClosesOneConnection_shouldContinueOnOther(
        self, distributed_network: DistributedNetwork, closed: int
    ):
        network = distributed_network._network
        connections = [await connect_child(distributed_network, 'child') for _ in range(2)]
        # The depth is that of the child, whichever connection it was sent over
        await receive(distributed_network, connections[closed], DistributedChildDepth.Request(2))
        network.send_server_messages.reset_mock()
        other = connections[1 - closed]

        await close(distributed_network, connections[closed])

        assert [child.connection for child in distributed_network.children] == [other]
        network.send_server_messages.assert_not_awaited()
        # The values could have changed since the older connection was made
        values = call(DistributedBranchLevel.Request(0), DistributedBranchRoot.Request(DEFAULT_USERNAME))
        assert other.queue_messages.call_args_list == ([values] if closed == 1 else [])

        other.queue_messages.reset_mock()
        await receive_embedded_search(distributed_network)
        other.queue_messages.assert_called_once_with(SEARCH.serialize())

        await close(distributed_network, other)

        assert distributed_network.children == []
        assert distributed_network.distributed_peers == []
        network.send_server_messages.assert_awaited_once_with(ChildDepth.Request(0))

    @pytest.mark.asyncio
    async def test_thirdConnectionFromChild_shouldDisconnectOldest(self, distributed_network: DistributedNetwork):
        first, second, third = [await connect_child(distributed_network, 'child') for _ in range(3)]

        first.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)
        second.disconnect.assert_not_awaited()
        third.disconnect.assert_not_awaited()
        assert [child.connection for child in distributed_network.children] == [third]
        assert [peer.connection for peer in distributed_network.distributed_peers] == [second, third]

        await close(distributed_network, third)
        assert [child.connection for child in distributed_network.children] == [second]

    @pytest.mark.asyncio
    async def test_setParent_shouldKeepBothConnectionsOfChild(self, distributed_network: DistributedNetwork):
        parent = await add_potential_parent(distributed_network, 'parent')
        connections = [await connect_child(distributed_network, 'child') for _ in range(2)]
        distributed_network._network.peer_connections.extend(connections)

        await receive(
            distributed_network,
            parent,
            DistributedBranchLevel.Request(0),
            DistributedBranchRoot.Request('parent'),
            SEARCH,
        )

        assert distributed_network.parent.connection == parent
        for connection in connections:
            connection.disconnect.assert_not_awaited()

        await distributed_network.reset()
        for connection in connections:
            connection.disconnect.assert_awaited_once_with(CloseReason.REQUESTED)

    @pytest.mark.asyncio
    async def test_newChild_shouldAdvertiseDistributedValues(
        self,
        distributed_network: DistributedNetwork,
    ):

        distributed_network.parent_min_speed = 1
        distributed_network.parent_speed_ratio = 50
        distributed_network._max_children = 1
        distributed_network._accept_children = True

        parent = DistributedPeer(username='user0', connection=AsyncMock(), branch_level=0, branch_root='user0')
        distributed_network.parent = parent
        distributed_network.distributed_peers = [parent]

        new_child_connection = AsyncMock()
        new_child_connection.username = 'user2'
        new_child_connection.connection_type = 'D'

        await distributed_network._event_bus.emit(
            PeerInitializedEvent(connection=new_child_connection, requested=False)
        )

        new_child_connection.send_message.assert_has_awaits(
            [
                call(DistributedBranchLevel.Request(parent.branch_level + 1)),
                call(DistributedBranchRoot.Request(parent.branch_root)),
            ]
        )
        assert len(distributed_network.children) == 1
        child = distributed_network.children[0]
        assert child.username == 'user2'
        assert child.connection == new_child_connection

    @pytest.mark.asyncio
    async def test_newChild_noParent_shouldAdvertiseOurselvesAsRoot(
        self,
        distributed_network: DistributedNetwork,
    ):
        """SoulSeekQt reports an empty branch root to the server when it does not
        receive the branch root from its parent
        """
        distributed_network._max_children = 1

        new_child_connection = AsyncMock()
        new_child_connection.username = 'user2'
        new_child_connection.connection_type = 'D'

        await distributed_network._event_bus.emit(
            PeerInitializedEvent(connection=new_child_connection, requested=False)
        )

        assert new_child_connection.send_message.await_args_list == [
            call(DistributedBranchLevel.Request(0)),
            call(DistributedBranchRoot.Request(DEFAULT_USERNAME)),
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('username', ['user0', DEFAULT_USERNAME])
    async def test_receiveEmbeddedMessage_shouldPassOnAndEmit(
        self, distributed_network: DistributedNetwork, username: str
    ):
        """The children also need to receive the searches we made ourselves"""
        child = DistributedPeer(username='user2', connection=Mock())
        distributed_network.children = [child]
        events: list[MessageReceivedEvent] = []

        def on_message_received(event: MessageReceivedEvent):
            events.append(event)

        distributed_network._event_bus.register(MessageReceivedEvent, on_message_received)
        server = Mock(spec=ServerConnection)
        search = DistributedSearchRequest.Request(code=0x31, username=username, ticket=1, query='Query')
        embedded = EmbeddedDistributedMessage.Response(search.serialize()[4:])

        await distributed_network._event_bus.emit(MessageReceivedEvent(message=embedded, connection=server))

        child.connection.queue_messages.assert_called_once_with(search.serialize())
        assert [(event.message, event.connection) for event in events if event.message != embedded] == [
            (search, server)
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'distrib_message',
        [
            # Text that is not the same after decoding and encoding it again
            bytes.fromhex('03310000000500000075736572300100000002000000fffe'),
            # More data than expected
            bytes.fromhex('0331000000050000007573657230010000000100000061ffff'),
            # Unknown message
            bytes.fromhex('fe01020304'),
            # Incomplete message
            bytes.fromhex('0331'),
            # Embedded twice
            bytes.fromhex('5d0000000331000000050000007573657230010000000100000061'),
            # Not meant for us, but for the children
            bytes.fromhex('0401000000'),
        ],
    )
    async def test_receiveEmbeddedMessage_shouldPassOnUnchanged(
        self, distributed_network: DistributedNetwork, distrib_message: bytes
    ):
        child = DistributedPeer(username='user2', connection=Mock())
        distributed_network.children = [child]

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(
                message=EmbeddedDistributedMessage.Response(distrib_message), connection=Mock(spec=ServerConnection)
            )
        )

        child.connection.queue_messages.assert_called_once_with(
            len(distrib_message).to_bytes(4, 'little') + distrib_message
        )
        assert distributed_network.parent is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'search',
        [
            bytes.fromhex('0331000000050000007573657230010000000100000061'),
            # Username and query that are not encoded in UTF-8
            bytes.fromhex('0331000000040000007573e9720100000001000000e9'),
            # More data than expected
            bytes.fromhex('0331000000050000007573657230010000000100000061ffff'),
        ],
    )
    @pytest.mark.parametrize('embedded', [False, True])
    async def test_receiveSearchFromParent_shouldPassOnUnchanged(
        self, distributed_network: DistributedNetwork, search: bytes, embedded: bool
    ):
        parent = DistributedPeer(username='parent', connection=Mock(spec=PeerConnection, username='parent'))
        child = DistributedPeer(username='user2', connection=Mock())
        distributed_network.parent = parent
        distributed_network.distributed_peers = [parent]
        distributed_network.children = [child]
        content = bytes.fromhex('5d000000') + search if embedded else search
        raw_message = len(content).to_bytes(4, 'little') + content

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(
                message=DistributedMessage.deserialize_request(raw_message),
                connection=parent.connection,
                raw_message=raw_message,
            )
        )

        child.connection.queue_messages.assert_called_once_with(len(search).to_bytes(4, 'little') + search)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('has_parent', [False, True])
    @pytest.mark.parametrize(
        'message',
        [
            DistributedSearchRequest.Request(0x31, 'user0', 1, 'Query'),
            DistributedServerSearchRequest.Request(3, 0x31, 'user0', 1, 'Query'),
        ],
    )
    async def test_receiveSearchFromOtherPeer_shouldNotPassOn(
        self, distributed_network: DistributedNetwork, message, has_parent: bool
    ):
        children = [
            DistributedPeer(username=username, connection=Mock(username=username)) for username in ['user2', 'user3']
        ]
        distributed_network.children = children
        distributed_network.distributed_peers = list(children)
        if has_parent:
            distributed_network.parent = DistributedPeer(username='parent', connection=Mock())

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=message, connection=children[0].connection, raw_message=message.serialize())
        )

        for child in children:
            child.connection.queue_messages.assert_not_called()

    @pytest.mark.asyncio
    async def test_receiveServerSearchFromParent_unknownCode_shouldNotPassOn(
        self, distributed_network: DistributedNetwork
    ):
        parent = DistributedPeer(username='parent', connection=Mock(username='parent'))
        child = DistributedPeer(username='user2', connection=Mock())
        distributed_network.parent = parent
        distributed_network.distributed_peers = [parent]
        distributed_network.children = [child]
        message = DistributedServerSearchRequest.Request(4, 0x31, 'user0', 1, 'Query')

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=message, connection=parent.connection, raw_message=message.serialize())
        )

        child.connection.queue_messages.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('packed', [False, True])
    @pytest.mark.parametrize('content', APPLICATION_MESSAGES)
    async def test_receiveApplicationMessageFromParent_shouldOnlyPassOn(
        self, distributed_network: DistributedNetwork, content: bytes, packed: bool
    ):
        connection = await add_potential_parent(distributed_network, 'parent')
        await receive(distributed_network, connection, DistributedBranchLevel.Request(0), SEARCH)
        child = DistributedPeer(username='user2', connection=Mock())
        distributed_network.children = [child]
        distributed_network._last_search_time = 1.0

        await receive_raw(distributed_network, connection, content, packed)

        child.connection.queue_messages.assert_called_once_with(len(content).to_bytes(4, 'little') + content)
        assert distributed_network._last_search_time == 1.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize('packed', [False, True])
    @pytest.mark.parametrize('content', APPLICATION_MESSAGES)
    @pytest.mark.parametrize('has_branch_values', [False, True])
    async def test_receiveApplicationMessageFromPotentialParent_shouldNotSetParent(
        self, distributed_network: DistributedNetwork, content: bytes, packed: bool, has_branch_values: bool
    ):
        connection = await add_potential_parent(distributed_network, 'user3')
        if has_branch_values:
            await receive(distributed_network, connection, DistributedBranchLevel.Request(0))
        child = DistributedPeer(username='user2', connection=Mock())
        distributed_network.children = [child]
        last_search_time = distributed_network._last_search_time

        await receive_raw(distributed_network, connection, content, packed)

        assert distributed_network.parent is None
        assert distributed_network._last_search_time == last_search_time
        # Same peers as the ones we would accept a search request from
        assert child.connection.queue_messages.call_count == int(has_branch_values)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('has_parent', [False, True])
    async def test_receiveApplicationMessageFromChild_shouldNotPassOn(
        self, distributed_network: DistributedNetwork, has_parent: bool
    ):
        children = [
            DistributedPeer(
                username=username, connection=Mock(username=username), branch_level=1, branch_root='root'
            )
            for username in ['user2', 'user3']
        ]
        distributed_network.children = children
        distributed_network.distributed_peers = list(children)
        if has_parent:
            distributed_network.parent = DistributedPeer(username='parent', connection=Mock())

        await receive_raw(distributed_network, children[0].connection, APPLICATION_MESSAGES[0])

        for child in children:
            child.connection.queue_messages.assert_not_called()

    @pytest.mark.asyncio
    async def test_receiveApplicationMessageFromOtherPeer_hasParent_shouldNotPassOn(
        self, distributed_network: DistributedNetwork
    ):
        connection = await add_potential_parent(distributed_network, 'user3')
        await receive(distributed_network, connection, DistributedBranchLevel.Request(0))
        child = DistributedPeer(username='user2', connection=Mock())
        distributed_network.children = [child]
        distributed_network.parent = DistributedPeer(username='parent', connection=Mock())

        await receive_raw(distributed_network, connection, APPLICATION_MESSAGES[0])

        child.connection.queue_messages.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('content', APPLICATION_MESSAGES)
    async def test_receiveEmbeddedApplicationMessage_shouldPassOnOnce(
        self, distributed_network: DistributedNetwork, content: bytes
    ):
        child = DistributedPeer(username='user2', connection=Mock())
        distributed_network.children = [child]
        distributed_network._last_search_time = 1.0

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(
                message=EmbeddedDistributedMessage.Response(content), connection=Mock(spec=ServerConnection)
            )
        )

        child.connection.queue_messages.assert_called_once_with(len(content).to_bytes(4, 'little') + content)
        assert distributed_network._last_search_time == 1.0

    @pytest.mark.asyncio
    async def test_receiveEmbeddedMessage_empty_shouldIgnore(self, distributed_network: DistributedNetwork):
        child = DistributedPeer(username='user2', connection=Mock())
        distributed_network.children = [child]

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(
                message=EmbeddedDistributedMessage.Response(b''), connection=Mock(spec=ServerConnection)
            )
        )

        child.connection.queue_messages.assert_not_called()

    @pytest.mark.asyncio
    async def test_reset_shouldDisconnectParentAndChildren(
        self,
        distributed_network: DistributedNetwork,
    ):

        parent = DistributedPeer(username='user0', connection=AsyncMock(), branch_level=0, branch_root='user0')

        child = DistributedPeer(username='user2', connection=AsyncMock(), branch_level=2, branch_root='user0')
        distributed_network.parent = parent
        distributed_network.children = [child]
        distributed_network.distributed_peers = [parent, child]

        server = AsyncMock()
        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=ResetDistributed.Response(), connection=server)
        )

        parent.connection.disconnect.assert_awaited_once()
        child.connection.disconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_serverDisconnected_shouldResetSpeedValues(
        self,
        distributed_network: DistributedNetwork,
    ):

        network = AsyncMock()
        server = ServerConnection(hostname='1.2.3.4', port=1234, network=network)
        await distributed_network._event_bus.emit(
            ConnectionStateChangedEvent(connection=server, state=ConnectionState.CLOSED)
        )
        assert distributed_network.distributed_alive_interval is None
        assert distributed_network.parent_min_speed is None
        assert distributed_network.parent_speed_ratio is None
        assert distributed_network.parent_inactivity_timeout is None
        assert distributed_network.min_parents_in_cache is None

    @pytest.mark.asyncio
    async def test_parentDisconnected_shouldUnsetParent(
        self,
        distributed_network: DistributedNetwork,
    ):

        parent_username = 'user0'
        connection = PeerConnection(
            hostname='1.2.3.4', port=1234, network=AsyncMock(), username=parent_username, connection_type='D'
        )
        parent = DistributedPeer(
            username=parent_username, connection=connection, branch_level=0, branch_root=parent_username
        )

        distributed_network.parent = parent
        distributed_network.distributed_peers = [parent]

        await distributed_network._event_bus.emit(
            ConnectionStateChangedEvent(connection=connection, state=ConnectionState.CLOSED)
        )

        assert distributed_network.parent is None
        distributed_network._network.send_server_messages.assert_has_awaits(
            [call(BranchLevel.Request(0), BranchRoot.Request(DEFAULT_USERNAME), ToggleParentSearch.Request(True))]
        )

    @pytest.mark.asyncio
    async def test_branchValues_noSearch_shouldNotSetParent(self, distributed_network: DistributedNetwork):
        connections = [await add_potential_parent(distributed_network, username) for username in ['user2', 'user3']]

        for connection in connections:
            await receive(
                distributed_network,
                connection,
                DistributedBranchLevel.Request(1),
                DistributedBranchRoot.Request('root'),
            )

        assert distributed_network.parent is None
        distributed_network._network.send_server_messages.assert_not_awaited()
        for connection in connections:
            connection.disconnect.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'search', [SEARCH, DistributedServerSearchRequest.Request(0x03, 0x31, 'user0', 1, 'Query')]
    )
    async def test_firstSearch_shouldSetParentAndPassOn(self, distributed_network: DistributedNetwork, search):
        """The children need to receive our branch values and the search"""
        child = DistributedPeer(username='child', connection=Mock())
        distributed_network.children = [child]
        first, second = [await add_potential_parent(distributed_network, username) for username in ['user2', 'user3']]
        for connection in [first, second]:
            await receive(
                distributed_network,
                connection,
                DistributedBranchLevel.Request(1),
                DistributedBranchRoot.Request('root'),
            )

        await receive(distributed_network, second, search)

        assert distributed_network.parent.connection is second
        first.disconnect.assert_awaited_once_with(reason=CloseReason.REQUESTED)
        second.disconnect.assert_not_awaited()
        distributed_network._network.send_server_messages.assert_awaited_once_with(
            BranchLevel.Request(2), BranchRoot.Request('root'), ToggleParentSearch.Request(False)
        )
        assert child.connection.queue_messages.call_args_list == [
            call(DistributedBranchLevel.Request(2), DistributedBranchRoot.Request('root')),
            call(SEARCH.serialize()),
        ]

        # Should not replace the parent
        await receive(distributed_network, first, SEARCH)
        assert distributed_network.parent.connection is second
        assert child.connection.queue_messages.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'values', [[], [DistributedBranchLevel.Request(1)], [DistributedBranchRoot.Request('root')]]
    )
    async def test_firstSearch_branchValuesUnknown_shouldSetParentOnNextSearch(
        self, distributed_network: DistributedNetwork, values: list
    ):
        connection = await add_potential_parent(distributed_network, 'user2')

        await receive(distributed_network, connection, *values, SEARCH)
        assert distributed_network.parent is None
        connection.disconnect.assert_not_awaited()

        await receive(
            distributed_network, connection, DistributedBranchLevel.Request(1), DistributedBranchRoot.Request('root')
        )
        assert distributed_network.parent is None

        await receive(distributed_network, connection, SEARCH)
        assert distributed_network.parent.connection is connection

    @pytest.mark.asyncio
    async def test_firstSearch_unknownCode_shouldNotSetParent(self, distributed_network: DistributedNetwork):
        message = DistributedServerSearchRequest.Request(0x04, 0x31, 'user0', 1, 'Query')
        connection = await add_potential_parent(distributed_network, 'user2')

        await receive(distributed_network, connection, DistributedBranchLevel.Request(0), message)

        assert distributed_network.parent is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'message,server_messages,values',
        [
            (DistributedBranchLevel.Request(3), [BranchLevel.Request(4)], (4, 'root')),
            (DistributedBranchRoot.Request('root2'), [BranchRoot.Request('root2')], (2, 'root2')),
            # The parent became the branch root
            (DistributedBranchLevel.Request(0), [BranchLevel.Request(1), BranchRoot.Request('parent')], (1, 'parent')),
            # Not changed
            (DistributedBranchLevel.Request(1), [], None),
            (DistributedBranchRoot.Request('root'), [], None),
        ],
    )
    async def test_parentChangesBranchValues_shouldNotifyServerAndChildren(
        self, distributed_network: DistributedNetwork, message, server_messages: list, values: Optional[tuple]
    ):
        connection = await add_potential_parent(distributed_network, 'parent')
        await receive(
            distributed_network,
            connection,
            DistributedBranchLevel.Request(1),
            DistributedBranchRoot.Request('root'),
            SEARCH,
        )
        distributed_network._network.send_server_messages.reset_mock()
        child = DistributedPeer(username='child', connection=Mock())
        distributed_network.children = [child]

        await receive(distributed_network, connection, message)

        assert distributed_network._network.send_server_messages.await_args_list == (
            [call(*server_messages)] if server_messages else []
        )
        assert child.connection.queue_messages.call_args_list == (
            [call(DistributedBranchLevel.Request(values[0]), DistributedBranchRoot.Request(values[1]))]
            if values
            else []
        )

    @pytest.mark.asyncio
    async def test_parentChangesBranchValues_changesBack_shouldNotifyServer(
        self, distributed_network: DistributedNetwork
    ):
        connection = await add_potential_parent(distributed_network, 'parent')
        await receive(distributed_network, connection, DistributedBranchLevel.Request(0), SEARCH)
        send_server_messages = distributed_network._network.send_server_messages
        send_server_messages.reset_mock()

        await receive(distributed_network, connection, DistributedBranchLevel.Request(3))
        await receive(distributed_network, connection, DistributedBranchLevel.Request(0))

        assert send_server_messages.await_args_list == [call(BranchLevel.Request(4)), call(BranchLevel.Request(1))]

    @pytest.mark.asyncio
    async def test_parentChangesBranchValues_noSession_shouldStore(self, distributed_network: DistributedNetwork):
        connection = await add_potential_parent(distributed_network, 'parent')
        parent = distributed_network.get_distributed_peer(connection)
        parent.branch_level, parent.branch_root = 1, 'root'
        distributed_network.parent = parent
        distributed_network._session = None

        await receive(
            distributed_network, connection, DistributedBranchLevel.Request(3), DistributedBranchRoot.Request('root2')
        )

        assert (parent.branch_level, parent.branch_root) == (3, 'root2')
        distributed_network._network.send_server_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_searchFromChild_shouldNotSetParent(self, distributed_network: DistributedNetwork):
        connection = await add_potential_parent(distributed_network, 'child')
        distributed_network.children = [distributed_network.get_distributed_peer(connection)]

        await receive(distributed_network, connection, DistributedBranchLevel.Request(0), SEARCH)

        assert distributed_network.parent is None

    @pytest.mark.asyncio
    async def test_latePotentialParent_hasParent_shouldDisconnect(self, distributed_network: DistributedNetwork):
        distributed_network.parent = DistributedPeer(username='parent', connection=Mock())

        other = await add_potential_parent(distributed_network, 'user2')
        same = await add_potential_parent(distributed_network, 'parent')

        other.disconnect.assert_awaited_once_with(reason=CloseReason.REQUESTED)
        same.disconnect.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'sender,message,should_disconnect',
        [
            ('parent', SEARCH, False),
            ('server', SEARCH, False),
            ('other', SEARCH, True),
            ('parent', DistributedBranchLevel.Request(1), True),
        ],
    )
    async def test_parentTimeout(
        self, distributed_network: DistributedNetwork, sender: str, message, should_disconnect: bool
    ):
        """Only search requests from the parent or server keep the parent"""
        parent = await add_potential_parent(distributed_network, 'parent')
        connections = {'parent': parent, 'server': Mock(spec=ServerConnection), 'other': Mock(spec=PeerConnection)}
        await receive(distributed_network, parent, DistributedBranchLevel.Request(0), SEARCH)

        await distributed_network._parent_timeout_job()
        parent.disconnect.assert_not_awaited()

        distributed_network._last_search_time = time.monotonic() - PARENT_SEARCH_TIMEOUT - 1
        await receive(distributed_network, connections[sender], message)
        await distributed_network._parent_timeout_job()

        assert parent.disconnect.await_args_list == ([call(CloseReason.TIMEOUT)] if should_disconnect else [])

    @pytest.mark.asyncio
    async def test_parentTimeout_whileSettingParent_shouldNotDisconnect(self, distributed_network: DistributedNetwork):
        """The timeout is checked while the other potential parents are being
        disconnected
        """
        distributed_network._last_search_time = time.monotonic() - PARENT_SEARCH_TIMEOUT - 1
        connection = await add_potential_parent(distributed_network, 'parent')
        other = await add_potential_parent(distributed_network, 'user2')

        async def disconnect(reason: CloseReason):
            await distributed_network._parent_timeout_job()

        other.disconnect.side_effect = disconnect

        await receive(distributed_network, connection, DistributedBranchLevel.Request(0), SEARCH)

        other.disconnect.assert_awaited_once()
        connection.disconnect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_parentTimeout_noParent_shouldDoNothing(self, distributed_network: DistributedNetwork):
        connection = await add_potential_parent(distributed_network, 'user2')

        await distributed_network._parent_timeout_job()

        connection.disconnect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_startStop_shouldRunParentTimeoutTask(self, distributed_network: DistributedNetwork):
        await distributed_network.start()
        assert distributed_network._parent_timeout_task.is_running()

        tasks = await distributed_network.stop()
        await asyncio.gather(*tasks, return_exceptions=True)

        assert len(tasks) == 1
        assert not distributed_network._parent_timeout_task.is_running()

    @pytest.mark.asyncio
    async def test_newConnectionFromParent_shouldReplaceParentConnection(self, distributed_network: DistributedNetwork):
        """The peer makes a second connection and continues on that connection,
        other peers can't replace the parent
        """
        first, second, other = [
            await add_potential_parent(distributed_network, username) for username in ['parent', 'parent', 'user2']
        ]
        level = DistributedBranchLevel.Request(0)

        await receive(distributed_network, first, level, SEARCH)
        assert distributed_network.parent.connection is first
        first.disconnect.assert_not_awaited()
        second.disconnect.assert_not_awaited()
        other.disconnect.assert_awaited_once_with(reason=CloseReason.REQUESTED)

        await receive(distributed_network, second, level)
        assert distributed_network.parent.connection is second
        first.disconnect.assert_awaited_once_with(reason=CloseReason.REQUESTED)
        second.disconnect.assert_not_awaited()

        await distributed_network._event_bus.emit(
            ConnectionStateChangedEvent(connection=first, state=ConnectionState.CLOSED)
        )
        assert distributed_network.parent.connection is second

        await receive(distributed_network, other, level)
        assert distributed_network.parent.connection is second

    @pytest.mark.asyncio
    async def test_searchOverSecondConnectionOfParent_shouldDisconnectOlder(
        self, distributed_network: DistributedNetwork
    ):
        """The parent uses the second connection, newer connections are kept"""
        first, second, third = [await add_potential_parent(distributed_network, 'parent') for _ in range(3)]
        level = DistributedBranchLevel.Request(0)

        await receive(distributed_network, first, level)
        await receive(distributed_network, second, level, SEARCH)

        assert distributed_network.parent.connection is second
        first.disconnect.assert_awaited_once_with(reason=CloseReason.REQUESTED)
        second.disconnect.assert_not_awaited()
        third.disconnect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_childDisconnected_shouldUnsetChild(
        self,
        distributed_network: DistributedNetwork,
    ):

        child_username = 'user2'
        connection = PeerConnection(
            hostname='1.2.3.4', port=1234, network=AsyncMock(), username=child_username, connection_type='D'
        )

        child = DistributedPeer(username=child_username, connection=connection, branch_level=2, branch_root='user0')

        distributed_network.children = [child]
        distributed_network.distributed_peers = [child]

        await distributed_network._event_bus.emit(
            ConnectionStateChangedEvent(connection=connection, state=ConnectionState.CLOSED)
        )

        assert child not in distributed_network.children
        assert child not in distributed_network.distributed_peers

    @pytest.mark.asyncio
    @pytest.mark.parametrize('has_parent', [True, False])
    async def test_receiveChildDepth_shouldAdvertiseHighestDepth(
        self,
        distributed_network: DistributedNetwork,
        has_parent: bool,
    ):

        children = [
            DistributedPeer(
                username=f'child{idx}',
                connection=PeerConnection(
                    hostname='1.2.3.4', port=1234, network=AsyncMock(), username=f'child{idx}', connection_type='D'
                ),
            )
            for idx in range(3)
        ]
        distributed_network.children = children
        distributed_network.distributed_peers = list(children)

        parent = DistributedPeer(username='parent', connection=AsyncMock())
        if has_parent:
            distributed_network.parent = parent

        # The last child never advertises a depth
        for child, depth in zip(children, [3, 1]):
            await distributed_network._event_bus.emit(
                MessageReceivedEvent(message=DistributedChildDepth.Request(depth), connection=child.connection)
            )

        assert [child.child_depth for child in children] == [3, 1, None]
        if has_parent:
            assert parent.connection.send_message.await_args_list == [call(DistributedChildDepth.Request(4))] * 2
            distributed_network._network.send_server_messages.assert_not_awaited()

        else:
            assert (
                distributed_network._network.send_server_messages.await_args_list == [call(ChildDepth.Request(4))] * 2
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'depths,expected_depth',
        [
            # Highest depth disconnects
            ([3, 1], 2),
            # Remaining child never advertised a depth
            ([3, None], 0),
            # Only child disconnects
            ([3], 0),
            # Highest depth does not change
            ([1, 3], None),
            ([3, 3], None),
            ([None, 3], None),
        ],
    )
    @pytest.mark.parametrize('has_parent', [True, False])
    async def test_childDisconnected_shouldAdvertiseChangedDepth(
        self,
        distributed_network: DistributedNetwork,
        depths: list[Optional[int]],
        expected_depth: Optional[int],
        has_parent: bool,
    ):

        children = [
            DistributedPeer(
                username=f'child{idx}',
                connection=PeerConnection(
                    hostname='1.2.3.4', port=1234, network=AsyncMock(), username=f'child{idx}', connection_type='D'
                ),
                child_depth=depth,
            )
            for idx, depth in enumerate(depths)
        ]
        distributed_network.children = list(children)
        distributed_network.distributed_peers = list(children)

        parent = DistributedPeer(username='parent', connection=AsyncMock())
        if has_parent:
            distributed_network.parent = parent

        await distributed_network._event_bus.emit(
            ConnectionStateChangedEvent(connection=children[0].connection, state=ConnectionState.CLOSED)
        )

        expected_parent = []
        expected_server = []
        if expected_depth is not None:
            if has_parent:
                expected_parent = [call(DistributedChildDepth.Request(expected_depth))]
            else:
                expected_server = [call(ChildDepth.Request(expected_depth))]

        assert parent.connection.send_message.await_args_list == expected_parent
        assert distributed_network._network.send_server_messages.await_args_list == expected_server

    @staticmethod
    def _create_child_connection(idx: int) -> PeerConnection:
        connection = PeerConnection(
            hostname='1.2.3.4', port=1234, network=AsyncMock(), username=f'child{idx}', connection_type='D'
        )
        connection.send_message = AsyncMock()
        connection.disconnect = AsyncMock()
        return connection

    @staticmethod
    def _get_advertised_accept_children(distributed_network: DistributedNetwork) -> list[bool]:
        return [
            message.accept
            for args in distributed_network._network.send_server_messages.await_args_list
            for message in args.args
            if isinstance(message, AcceptChildren.Request)
        ]

    @pytest.mark.asyncio
    async def test_maxChildrenReached_shouldAdvertiseNotAccepting(self, distributed_network: DistributedNetwork):
        distributed_network._max_children = 2
        connections = [self._create_child_connection(idx) for idx in range(4)]

        async def connect(connection: PeerConnection):
            await distributed_network._event_bus.emit(PeerInitializedEvent(connection, requested=False))

        async def disconnect(connection: PeerConnection):
            await distributed_network._event_bus.emit(
                ConnectionStateChangedEvent(connection=connection, state=ConnectionState.CLOSED)
            )

        await connect(connections[0])
        assert self._get_advertised_accept_children(distributed_network) == []

        await connect(connections[1])
        assert self._get_advertised_accept_children(distributed_network) == [False]

        # Rejected, nothing changes
        await connect(connections[2])
        connections[2].disconnect.assert_awaited_once_with(CloseReason.REQUESTED)
        await disconnect(connections[2])
        assert self._get_advertised_accept_children(distributed_network) == [False]

        await disconnect(connections[0])
        assert self._get_advertised_accept_children(distributed_network) == [False, True]

        await connect(connections[3])
        assert self._get_advertised_accept_children(distributed_network) == [False, True, False]
        assert [child.username for child in distributed_network.children] == ['child1', 'child3']

    @pytest.mark.asyncio
    @pytest.mark.parametrize('speed,max_children,expected', [(10240, 2, False), (15360, 3, True), (0, 0, False)])
    async def test_maxChildrenChanged_shouldCompareToCurrentChildren(
        self,
        distributed_network: DistributedNetwork,
        speed: int,
        max_children: int,
        expected: bool,
    ):

        children = [DistributedPeer(f'child{idx}', self._create_child_connection(idx)) for idx in range(2)]
        distributed_network.children = list(children)
        distributed_network.distributed_peers = list(children)

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(message=create_get_user_stats_response(speed), connection=AsyncMock())
        )

        assert distributed_network._max_children == max_children
        assert self._get_advertised_accept_children(distributed_network) == [expected]
        # Existing children are kept
        assert distributed_network.children == children
        for child in children:
            child.connection.disconnect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_childDisconnected_noSession_shouldAcceptChildrenAgain(self, distributed_network: DistributedNetwork):
        child = DistributedPeer('child0', self._create_child_connection(0))
        distributed_network.children = [child]
        distributed_network.distributed_peers = [child]
        distributed_network._max_children = 1
        distributed_network._accept_children = False
        distributed_network._session = None

        await distributed_network._event_bus.emit(
            ConnectionStateChangedEvent(connection=child.connection, state=ConnectionState.CLOSED)
        )

        assert distributed_network._accept_children is True
        distributed_network._network.send_server_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_receivePotentialParents_shouldConnect(
        self,
        distributed_network: DistributedNetwork,
    ):

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(
                message=PotentialParents.Response(
                    [PotentialParent('user111', '1.1.1.1', 1111), PotentialParent('user222', '2.2.2.2', 2222)]
                ),
                connection=None,
            )
        )

        await asyncio.gather(*distributed_network._potential_parent_tasks)

        distributed_network._network.create_peer_connection.assert_has_awaits(
            [call('user111', 'D', ip='1.1.1.1', port=1111), call('user222', 'D', ip='2.2.2.2', port=2222)]
        )
        assert 'user111' in distributed_network.potential_parents
        assert 'user222' in distributed_network.potential_parents

    @pytest.mark.asyncio
    async def test_receivePotentialParents_hasParent_shouldNotConnect(self, distributed_network: DistributedNetwork):
        distributed_network.parent = DistributedPeer(username='parent', connection=Mock())

        await distributed_network._event_bus.emit(
            MessageReceivedEvent(
                message=PotentialParents.Response([PotentialParent('user111', '1.1.1.1', 1111)]), connection=None
            )
        )

        assert not distributed_network._potential_parent_tasks
        assert 'user111' not in distributed_network.potential_parents

    @pytest.mark.asyncio
    async def test_receivePotentialParents_repeated_shouldOnlyConnectNew(self, distributed_network: DistributedNetwork):
        """The server repeats the message until we have a parent"""
        await add_potential_parent(distributed_network, 'connected')
        entries = [
            PotentialParent(username, '1.1.1.1', 1111)
            for username in ['connected', 'connecting', 'connecting', 'failed', 'new']
        ]
        connecting = asyncio.Event()

        async def create_peer_connection(username: str, *args, **kwargs):
            if username == 'connecting':
                await connecting.wait()

            raise ConnectionError

        create = distributed_network._network.create_peer_connection
        create.side_effect = create_peer_connection

        async def receive_potential_parents(entries):
            create.reset_mock()
            await distributed_network._event_bus.emit(
                MessageReceivedEvent(message=PotentialParents.Response(entries), connection=None)
            )
            # Let the attempts fail
            for _ in range(3):
                await asyncio.sleep(0)

            return [args.args[0] for args in create.await_args_list]

        assert await receive_potential_parents(entries[:4]) == ['connecting', 'failed']
        assert await receive_potential_parents(entries) == ['failed', 'new']

        connecting.set()
        await asyncio.gather(*distributed_network._potential_parent_tasks, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_receivePotentialParents_notEnabled_shouldNotConnect(
        self,
        distributed_network: DistributedNetwork,
    ):

        distributed_network._settings.debug.search_for_parent = False
        await distributed_network._event_bus.emit(
            MessageReceivedEvent(
                message=PotentialParents.Response(
                    [
                        PotentialParent('user111', '1.1.1.1', 1111),
                    ]
                ),
                connection=None,
            )
        )

        await asyncio.gather(*distributed_network._potential_parent_tasks)

        distributed_network._network.create_peer_connection.assert_not_awaited()
        assert 'user111' not in distributed_network.potential_parents
