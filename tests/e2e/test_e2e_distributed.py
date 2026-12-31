from aioslsk.client import SoulSeekClient
from aioslsk.events import MessageReceivedEvent
from aioslsk.network.network import PeerConnectMode
from aioslsk.protocol.messages import DistributedSearchRequest, EmbeddedDistributedMessage
from .mock.server import MockServer
from .fixtures import mock_server, clients
from .utils import (
    add_to_branch,
    wait_for_potential_parent,
    wait_until_clients_initialized,
    wait_until_client_has_parent,
    wait_until_client_has_no_parent,
    wait_for_search_request,
    wait_until_peer_has_parent,
)
import asyncio
import pytest


async def set_upload_speed_for_client(
    mock_server: MockServer,
    client: SoulSeekClient,
    value: int = 10000,
):

    username = client.settings.credentials.username
    await mock_server.set_upload_speed(username, uploads=10, speed=value)


async def set_upload_speed_for_clients(
    mock_server: MockServer,
    clients: list[SoulSeekClient],
    value: int = 10000,
):
    """Sets a dummy upload speed on the mock server for all clients. This is
    necessary in order for the clients to accept children
    """
    await asyncio.gather(*[set_upload_speed_for_client(mock_server, client, value=value) for client in clients])


class TestE2EDistributed:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [2], indirect=True)
    async def test_level1_user(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
    ):

        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2 = clients
        client1_user = client1.settings.credentials.username
        client2_user = client2.settings.credentials.username

        await add_to_branch(mock_server, [client1, client2])

        # Verify CLIENT 1
        assert client1.distributed_network.parent is None

        assert len(client1.distributed_network.children) == 1
        assert client1.distributed_network.children[0].username == client2_user

        # Verify CLIENT 2
        assert client2.distributed_network.parent is not None
        assert client2.distributed_network.parent.username == client1_user
        assert client2.distributed_network.parent.branch_root == client1_user
        assert client2.distributed_network.parent.branch_level == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [3], indirect=True)
    async def test_level2_user(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
    ):

        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2, client3 = clients
        client1_user = client1.settings.credentials.username
        client2_user = client2.settings.credentials.username
        client3_user = client3.settings.credentials.username

        ### Make CLIENT 1 parent of CLIENT 2

        await add_to_branch(mock_server, [client1, client2])

        ### Make CLIENT 2 parent of CLIENT 3

        await add_to_branch(mock_server, [client1, client2, client3])

        # Verify CLIENT 1
        assert client1.distributed_network.parent is None

        assert len(client1.distributed_network.children) == 1
        assert client1.distributed_network.children[0].username == client2_user

        # Verify CLIENT 2
        assert client2.distributed_network.parent is not None
        assert client2.distributed_network.parent.username == client1_user
        assert client2.distributed_network.parent.branch_root == client1_user
        assert client2.distributed_network.parent.branch_level == 0

        assert len(client2.distributed_network.children) == 1
        assert client2.distributed_network.children[0].username == client3_user

        # Verify CLIENT 3
        assert client3.distributed_network.parent is not None
        assert client3.distributed_network.parent.username == client2_user
        assert client3.distributed_network.parent.branch_root == client1_user
        # Our parent should be at 1 (meaning we are at 2)
        assert client3.distributed_network.parent.branch_level == 1

        assert len(client3.distributed_network.children) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [3], indirect=True)
    async def test_level2_sendSearchRequest(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
    ):
        """Tests if clients on multiple levels in the network receive a search
        request
        """
        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2, client3 = clients
        client1_user = client1.settings.credentials.username
        client2_user = client2.settings.credentials.username
        client3_user = client3.settings.credentials.username
        searching_user = 'user004'

        ### Make CLIENT 1 parent of CLIENT 2
        await add_to_branch(mock_server, [client1, client2])

        ### Make CLIENT 2 parent of CLIENT 3
        await add_to_branch(mock_server, [client1, client2, client3])

        # Perform search
        await mock_server.send_search_request(username=client1_user, sender=searching_user, query='bogus', ticket=1)

        await wait_for_search_request(client1)
        await wait_for_search_request(client2)
        await wait_for_search_request(client3)

        for client in [client1, client2, client3]:
            rec_search = client.searches.received_searches.pop()
            assert rec_search.username == searching_user
            assert rec_search.query == 'bogus'

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [3], indirect=True)
    async def test_level2_sendSearchRequest_notUTF8(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
    ):
        """Tests if every level receives the bytes that were sent by the server,
        also if the username and query are not encoded in UTF-8
        """
        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2, client3 = clients
        users = [client.settings.credentials.username for client in clients]

        await add_to_branch(mock_server, [client1, client2])

        await add_to_branch(mock_server, [client1, client2, client3])

        received: list[bytes | None] = []

        def on_message_received(event: MessageReceivedEvent):
            if isinstance(event.message, DistributedSearchRequest.Request):
                received.append(event.raw_message)

        client2.events.register(MessageReceivedEvent, on_message_received)
        client3.events.register(MessageReceivedEvent, on_message_received)

        search = bytes.fromhex('0331000000040000007573e9720100000001000000e9')
        await mock_server.find_peer_by_name(users[0]).send_message(EmbeddedDistributedMessage.Response(search))

        await wait_for_search_request(client3)

        assert received == [len(search).to_bytes(4, 'little') + search] * 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [3], indirect=True)
    async def test_select_parent_on_search(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
    ):
        """The first potential parent that sends a search becomes the parent"""
        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2, client3 = clients
        user1, user2, user3 = [client.settings.credentials.username for client in clients]

        # Repeated by the server as long as there is no parent
        for _ in range(2):
            await mock_server.send_potential_parents(user3, [user1, user2])
            await wait_for_potential_parent(client3, user1)
            await wait_for_potential_parent(client3, user2)

        assert client3.distributed_network.parent is None
        assert len(client1.distributed_network.children) == 1
        assert len(client2.distributed_network.children) == 1
        assert mock_server.find_peer_by_name(user3).user.enable_parent_search

        await mock_server.send_search_request(username=user2, sender='user004', query='bogus', ticket=1)
        await wait_for_search_request(client3)

        assert client3.distributed_network.parent.username == user2
        await wait_until_peer_has_parent(mock_server, user3, 1, user2)
        async with asyncio.timeout(3):
            while client1.distributed_network.children:
                await asyncio.sleep(0.01)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [2], indirect=True)
    @pytest.mark.parametrize("close_first", [False, True])
    async def test_parent_replaces_connection(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
        close_first: bool,
    ):
        """The direct and indirect connection both succeed, the parent closes
        the first connection and continues on the second one. This is what
        SoulSeekQt does
        """
        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2 = clients
        client1_user = client1.settings.credentials.username
        client2_user = client2.settings.credentials.username
        client2.settings.network.peer.connect_mode = PeerConnectMode.RACE

        parent_added = asyncio.Event()
        replaced = asyncio.Event()
        connect_to_peer = client1.network._handle_connect_to_peer

        async def wait_until_parent_connection_incoming():
            async with asyncio.timeout(3):
                while not (parent := client2.distributed_network.parent) or not parent.connection.incoming:
                    await asyncio.sleep(0.01)

        async def replace_connection(message):
            await parent_added.wait()
            first_connection = client1.distributed_network.children[0].connection
            if close_first:
                await first_connection.disconnect()

            # Otherwise the second connection is closed instead of the first
            client1.distributed_network.children.clear()
            await connect_to_peer(message)
            if not close_first:
                await wait_until_parent_connection_incoming()
                await first_connection.disconnect()

            replaced.set()

        client1.network._handle_connect_to_peer = replace_connection

        await add_to_branch(mock_server, [client1, client2])
        parent_added.set()
        async with asyncio.timeout(5):
            await replaced.wait()

        # If the first connection was closed before the second connection was
        # made then the parent is selected again
        await wait_for_potential_parent(client2, client1_user)
        await mock_server.send_search_request(username=client1_user, sender='user004', query='bogus', ticket=1)
        await wait_for_search_request(client2)
        await wait_until_parent_connection_incoming()

        parent = client2.distributed_network.parent
        assert parent.username == client1_user
        assert parent.connection.incoming
        assert len(client2.network.get_active_peer_connections(client1_user, 'D')) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [3], indirect=True)
    async def test_parent_changes_branch_values(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
    ):
        """The branch root gets a parent itself, its child should report the new
        level and root to the server
        """
        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2, client3 = clients
        await add_to_branch(mock_server, [client2, client3])
        await add_to_branch(mock_server, [client1, client2])

        root = client1.settings.credentials.username
        await wait_until_peer_has_parent(mock_server, client3.settings.credentials.username, 2, root)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [2], indirect=True)
    async def test_parent_search_timeout(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
        monkeypatch: pytest.MonkeyPatch,
    ):
        """The parent is still connected but stopped sending searches"""
        monkeypatch.setattr('aioslsk.distributed.PARENT_SEARCH_TIMEOUT', 0.3)
        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2 = clients
        await add_to_branch(mock_server, [client1, client2])

        timeout_task = client2.distributed_network._parent_timeout_task
        assert timeout_task.is_running()

        # Use a shorter interval
        await asyncio.gather(timeout_task.cancel(), return_exceptions=True)
        timeout_task.interval = 0.05
        timeout_task.start()

        await wait_until_client_has_no_parent(client2)
        user = mock_server.find_user_by_name(client2.settings.credentials.username)
        async with asyncio.timeout(3):
            while client1.distributed_network.children or not user.enable_parent_search:
                await asyncio.sleep(0.01)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [2], indirect=True)
    async def test_parent_disconnect(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
    ):

        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2 = clients
        client1_user = client1.settings.credentials.username
        client2_user = client2.settings.credentials.username

        ### Make CLIENT 1 parent of CLIENT 2
        await add_to_branch(mock_server, [client1, client2])

        # Disconnect the parent
        await client1.stop()

        await wait_until_client_has_no_parent(client2)

        # Verify CLIENT 1
        assert len(client1.distributed_network.children) == 0

        # Verify CLIENT 2
        assert client2.distributed_network.parent is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clients", [2], indirect=True)
    async def test_child_disconnect(
        self,
        mock_server: MockServer,
        clients: list[SoulSeekClient],
    ):

        await set_upload_speed_for_clients(mock_server, clients)
        await wait_until_clients_initialized(mock_server, amount=len(clients))

        client1, client2 = clients
        client1_user = client1.settings.credentials.username
        client2_user = client2.settings.credentials.username

        ### Make CLIENT 1 parent of CLIENT 2
        await add_to_branch(mock_server, [client1, client2])

        # Disconnect the child
        await client2.stop()

        await wait_until_client_has_no_parent(client2)

        # Verify CLIENT 1
        assert len(client1.distributed_network.children) == 0

        # Verify CLIENT 2
        assert client2.distributed_network.parent is None
