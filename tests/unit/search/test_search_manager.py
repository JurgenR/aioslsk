from aioslsk.events import MessageReceivedEvent, SearchResultEvent
from aioslsk.protocol.primitives import FileData
from aioslsk.protocol.messages import (
    DistributedSearchRequest,
    DistributedApplicationMessage,
    DistributedServerSearchRequest,
    UserSearch,
    FileSearch,
    RoomSearch,
    PeerSearchReply,
)
from aioslsk.search.manager import SearchManager
from aioslsk.search.model import SearchType, SearchRequest
from aioslsk.session import Session
from aioslsk.settings import Settings
from aioslsk.user.model import User

import pytest
from unittest.mock import AsyncMock, Mock, call


DEFAULT_USER = 'testuser0'
DEFAULT_SETTINGS = {'credentials': {'username': DEFAULT_USER, 'password': 'password0'}}


@pytest.fixture
def manager() -> SearchManager:
    network = Mock()
    network.send_server_messages = AsyncMock()
    event_bus = Mock()
    event_bus.emit = AsyncMock()
    event_bus.register = Mock()
    shares_manager = Mock()
    transfer_manager = Mock()

    return SearchManager(Settings(**DEFAULT_SETTINGS), event_bus, shares_manager, transfer_manager, network)


class TestSearchManager:
    @pytest.mark.asyncio
    async def test_search(self, manager: SearchManager):
        request = await manager.search('query')

        assert request.search_type == SearchType.NETWORK
        assert request.ticket is not None
        assert request.query == 'query'
        assert request.username is None
        assert request.room is None

        assert request.ticket in manager.requests

        manager._network.send_server_messages.assert_awaited_once_with(FileSearch.Request(request.ticket, 'query'))

    @pytest.mark.asyncio
    async def test_searchUser(self, manager: SearchManager):
        request = await manager.search_user('user0', 'query')

        assert request.search_type == SearchType.USER
        assert request.ticket is not None
        assert request.query == 'query'
        assert request.username == 'user0'
        assert request.room is None

        assert request.ticket in manager.requests

        manager._network.send_server_messages.assert_awaited_once_with(
            UserSearch.Request('user0', request.ticket, 'query')
        )

    @pytest.mark.asyncio
    async def test_searchRoom(self, manager: SearchManager):
        request = await manager.search_room('room0', 'query')

        assert request.search_type == SearchType.ROOM
        assert request.ticket is not None
        assert request.query == 'query'
        assert request.username is None
        assert request.room == 'room0'

        assert request.ticket in manager.requests

        manager._network.send_server_messages.assert_awaited_once_with(
            RoomSearch.Request('room0', request.ticket, 'query')
        )

    @pytest.mark.asyncio
    async def test_onPeerSearchReply_shouldStoreResultsAndEmit(
        self,
        manager: SearchManager,
    ):

        TICKET = 1234
        connection = AsyncMock()

        manager.requests[TICKET] = SearchRequest(TICKET, 'search', SearchType.NETWORK)

        reply_message = PeerSearchReply.Request(
            'user0',
            TICKET,
            results=[FileData(1, 'myfile.mp3', 10000, 'mp3', attributes=[])],
            has_slots_free=True,
            avg_speed=100,
            queue_size=2,
            locked_results=[FileData(1, 'locked.mp3', 10000, 'mp3', attributes=[])],
        )
        await manager._on_peer_search_reply(reply_message, connection)

        assert 1 == len(manager.requests[TICKET].results)

        manager._event_bus.emit.assert_has_awaits(
            [call(SearchResultEvent(manager.requests[TICKET], manager.requests[TICKET].results[0]))]
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'message_class_args',
        [(DistributedSearchRequest.Request, ()), (DistributedServerSearchRequest.Request, (3,))],
    )
    @pytest.mark.parametrize(('username', 'should_reply'), [('user0', True), (DEFAULT_USER, False)])
    async def test_receiveDistributedSearch_shouldNotReplyToOurselves(
        self, manager: SearchManager, message_class_args, username: str, should_reply: bool
    ):
        manager._session = Session(
            user=User(name=DEFAULT_USER), ip_address='1.1.1.1', greeting='', client_version=100, minor_version=10
        )
        manager._query_shares_and_reply = AsyncMock()
        message_class, args = message_class_args

        await manager._on_message_received(
            MessageReceivedEvent(message_class(*args, 0x31, username, 1, 'Query'), connection=Mock())
        )

        assert manager._query_shares_and_reply.await_args_list == ([call(1, username, 'Query')] if should_reply else [])

    @pytest.mark.asyncio
    async def test_receiveDistributedApplicationMessage_shouldNotReply(self, manager: SearchManager):
        manager._session = Session(
            user=User(name=DEFAULT_USER), ip_address='1.1.1.1', greeting='', client_version=100, minor_version=10
        )
        manager._query_shares_and_reply = AsyncMock()
        # Same contents as a search request
        payload = DistributedSearchRequest.Request(0x31, 'user0', 1, 'Query').serialize()[9:]

        await manager._on_message_received(
            MessageReceivedEvent(DistributedApplicationMessage.Request(0x30, payload), connection=Mock())
        )

        manager._query_shares_and_reply.assert_not_awaited()
