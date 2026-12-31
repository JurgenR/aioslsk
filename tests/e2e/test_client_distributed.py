"""The distributed network between clients, over real connections"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace

import pytest

from aioslsk import DistributedSnapshot
from aioslsk._core.distributed import Distributed, Position, _Role
from aioslsk._transport.types import PeerKind
from aioslsk.config import Config, NetworkConfig
from aioslsk.events import SearchRequestReceived
from aioslsk.protocol import messages as m
from tests.e2e.mock.server import MockServer
from tests.e2e.test_client_downloads import (
    StrictClient,
    World,
    mock_server,
    world,
)
from tests.waiting import eventually

SPEED = 100_000


def network(client: StrictClient) -> Distributed:
    return client._run.distributed


async def start(world: World, server: MockServer, *names: str) -> list[StrictClient]:
    """Clients that are fast enough to have children"""
    clients = [await world.start(name) for name in names]
    for name, client in zip(names, clients, strict=True):
        await eventually(lambda name=name: server.find_peer_by_name(name).user.port)
        await server.set_upload_speed(name, uploads=10, speed=SPEED)
        await eventually(lambda client=client: network(client).max_children == SPEED // 5120)

    return clients


def knows_the_place_of(client: StrictClient, name: str) -> bool:
    return any(
        peer.role is _Role.CANDIDATE and peer.username == name and peer.level is not None and peer.root is not None
        for peer in network(client)._peers.values()
    )


async def join(server: MockServer, child: StrictClient, child_name: str, parent_name: str, place: Position) -> None:
    """Make one client the child of another"""
    await server.send_potential_parents(child_name, [parent_name])
    await eventually(lambda: knows_the_place_of(child, parent_name))
    assert network(child).parent is None

    # The first search makes it the parent
    await server.send_search_request(place.root, sender='first', query='first', ticket=0)
    await eventually(lambda: network(child).parent == parent_name)
    assert network(child).position == place
    values = server.distributed_tree
    await eventually(lambda: (values[child_name].root, values[child_name].level) == (place.root, place.level))
    await eventually(lambda: not server.find_peer_by_name(child_name).user.enable_parent_search)


class TestDistributed:
    async def test_the_server_knows_that_we_look_for_a_parent(self, world: World, mock_server):
        server, _ = mock_server
        await start(world, server, 'alice')

        user = server.find_peer_by_name('alice').user
        await eventually(lambda: user.enable_parent_search and user.accept_children)

    async def test_a_child_of_a_root(self, world: World, mock_server):
        server, _ = mock_server
        alice, bob = await start(world, server, 'alice', 'bob')

        await join(server, bob, 'bob', 'alice', Position('alice', 1))

        assert network(alice).parent is None
        assert network(alice).children == ('bob',)
        assert network(bob).children == ()

    async def test_what_an_application_sees(self, world: World, mock_server):
        server, _ = mock_server
        clients = await start(world, server, 'alice', 'bob', 'carol')
        alice, bob, carol = clients
        await join(server, bob, 'bob', 'alice', Position('alice', 1))
        await join(server, carol, 'carol', 'bob', Position('alice', 2))

        most = SPEED // 5120
        assert [client.session.distributed for client in clients] == [
            DistributedSnapshot(None, ('bob',), most, 'alice', 0),
            DistributedSnapshot('alice', ('carol',), most, 'alice', 1),
            DistributedSnapshot('bob', (), most, 'alice', 2),
        ]

        await carol.stop()
        assert carol.session.distributed == DistributedSnapshot()
        await eventually(lambda: bob.session.distributed.children == ())

    async def test_a_search_reaches_every_level(self, world: World, mock_server):
        server, _ = mock_server
        clients = await start(world, server, 'alice', 'bob', 'carol')
        _, bob, carol = clients
        await join(server, bob, 'bob', 'alice', Position('alice', 1))
        await join(server, carol, 'carol', 'bob', Position('alice', 2))
        assert network(bob).children == ('carol',)
        received: dict[str, list[object]] = {'alice': [], 'bob': [], 'carol': []}
        for events, client in zip(received.values(), clients, strict=True):
            client.events.on(SearchRequestReceived, events.append)
            # Who shares nothing does not search
            await _share(client, world)

        await server.send_search_request('alice', sender='searcher', query='bogus', ticket=1)

        await eventually(lambda: all(received.values()))
        expected = [SearchRequestReceived('searcher', 'bogus', 0)]
        assert received == {'alice': expected, 'bob': expected, 'carol': expected}

    async def test_a_search_is_not_changed_on_the_way(self, world: World, mock_server):
        """The username and query are not UTF-8"""
        server, _ = mock_server
        clients = await start(world, server, 'alice', 'bob', 'carol')
        _, bob, carol = clients
        await join(server, bob, 'bob', 'alice', Position('alice', 1))
        await join(server, carol, 'carol', 'bob', Position('alice', 2))
        search = bytes.fromhex('0331000000040000007573e9720100000001000000e9')
        parents = [network(client)._parent for client in (bob, carol)]

        await server.find_peer_by_name('alice').send_message(m.EmbeddedDistributedMessage.Response(search))

        expected = len(search).to_bytes(4, 'little') + search
        await eventually(lambda: [parent.frame for parent in parents] == [expected, expected])

    async def test_the_default_way_to_connect(self, world: World, mock_server, monkeypatch: pytest.MonkeyPatch):
        """A request to connect that is late does not cost the connection"""
        server, _ = mock_server
        config = world.config

        def default(name: str, **kwargs: object) -> Config:
            made = config(name, **kwargs)
            return replace(made, network=replace(made.network, connect_mode=NetworkConfig().connect_mode))

        monkeypatch.setattr(world, 'config', default)
        alice, bob = await start(world, server, 'alice', 'bob')
        await join(server, bob, 'bob', 'alice', Position('alice', 1))
        [connection] = network(alice)._children

        await server.on_connect_to_peer(
            m.ConnectToPeer.Request(12345, 'alice', PeerKind.DISTRIBUTED.value), server.find_peer_by_name('bob')
        )
        # The second connection came, and bob closed it
        await eventually(lambda: len(network(alice)._peers) == 2)
        await eventually(lambda: len(network(alice)._peers) == 1)

        assert list(network(alice)._children) == [connection]
        assert network(alice).children == ('bob',)
        assert network(bob).parent == 'alice'

    async def test_the_first_that_gives_a_search_is_the_parent(self, world: World, mock_server):
        server, _ = mock_server
        alice, bob, carol = await start(world, server, 'alice', 'bob', 'carol')
        await server.send_potential_parents('carol', ['alice', 'bob'])
        await eventually(lambda: knows_the_place_of(carol, 'alice') and knows_the_place_of(carol, 'bob'))
        assert network(carol).parent is None
        assert (network(alice).children, network(bob).children) == (('carol',), ('carol',))

        await server.send_search_request('bob', sender='searcher', query='bogus', ticket=1)

        await eventually(lambda: network(carol).parent == 'bob')
        await eventually(lambda: network(alice).children == ())
        assert network(bob).children == ('carol',)

    async def test_a_parent_that_cannot_be_connected_to(self, world: World, mock_server):
        """The parent connects to the child, because the server asks it to"""
        server, _ = mock_server
        alice, bob = await start(world, server, 'alice', 'bob')
        closed = await asyncio.start_server(lambda reader, writer: None, '127.0.0.1', 0)
        server.find_peer_by_name('alice').user.port = closed.sockets[0].getsockname()[1]
        closed.close()
        await closed.wait_closed()

        await join(server, bob, 'bob', 'alice', Position('alice', 1))

        assert network(alice).children == ('bob',)

    async def test_the_root_leaves_a_deep_tree(self, world: World, mock_server, monkeypatch: pytest.MonkeyPatch):
        """The others stay connected. The server does not know the root any
        more, who still names it is reset
        """
        server, _ = mock_server
        names = ('alice', 'bob', 'carol', 'dave')
        alice, bob, carol, dave = await start(world, server, *names)
        await join(server, bob, 'bob', 'alice', Position('alice', 1))
        await join(server, carol, 'carol', 'bob', Position('alice', 2))
        await join(server, dave, 'dave', 'carol', Position('alice', 3))
        resets: list[object] = []
        for name in names[1:]:
            peer = server.find_peer_by_name(name)
            monkeypatch.setattr(peer, 'send_message', _recording(peer.send_message, resets))

        find = server.find_peer_by_name
        monkeypatch.setattr(server, 'find_peer_by_name', lambda name: None if name == 'alice' else find(name))
        for connection in list(network(alice)._children):
            connection.abort()

        await eventually(lambda: network(dave).position == Position('bob', 2))
        await eventually(lambda: server.distributed_tree['dave'].root == 'bob')
        assert network(carol).position == Position('bob', 1)
        assert network(bob).children == ('carol',)
        assert network(carol).children == ('dave',)
        assert resets == []

    async def test_the_parent_stops(self, world: World, mock_server):
        server, _ = mock_server
        alice, bob, carol = await start(world, server, 'alice', 'bob', 'carol')
        await join(server, bob, 'bob', 'alice', Position('alice', 1))
        await join(server, carol, 'carol', 'bob', Position('alice', 2))

        await alice.stop()

        await eventually(lambda: network(bob).parent is None)
        assert len(network(alice)) == 0
        await eventually(lambda: network(carol).position == Position('bob', 1))
        await eventually(lambda: server.find_peer_by_name('bob').user.enable_parent_search)
        await eventually(lambda: server.distributed_tree['bob'].level == 0)

    async def test_a_child_stops(self, world: World, mock_server):
        server, _ = mock_server
        alice, bob = await start(world, server, 'alice', 'bob')
        await join(server, bob, 'bob', 'alice', Position('alice', 1))

        await bob.stop()

        await eventually(lambda: network(alice).children == ())
        assert len(network(bob)) == 0

    async def test_a_client_stops_while_it_looks_for_a_parent(
        self, world: World, mock_server, monkeypatch: pytest.MonkeyPatch
    ):
        server, _ = mock_server
        silent: list[asyncio.StreamWriter] = []

        async def say_nothing(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            silent.append(writer)
            await reader.read()
            writer.close()

        listener = await asyncio.start_server(say_nothing, '127.0.0.1', 0)
        alice, _ = await start(world, server, 'alice', 'bob')
        user = server.find_peer_by_name('bob').user
        user.port = listener.sockets[0].getsockname()[1]
        await server.send_potential_parents('alice', ['bob'])
        await eventually(lambda: silent)
        assert len(network(alice)) == 1

        distributed, close = network(alice), network(alice).close
        left: list[int] = []

        async def close_and_look() -> None:
            await close()
            left.append(len(distributed))

        monkeypatch.setattr(distributed, 'close', close_and_look)
        await alice.stop()

        # Ended by the network itself, not by what cleans up the tasks after it
        assert left == [0]
        listener.close()
        await listener.wait_closed()


def _recording(send: Callable[[object], Awaitable[None]], resets: list[object]) -> Callable[[object], Awaitable[None]]:
    async def send_message(message: object) -> None:
        if isinstance(message, m.ResetDistributed.Response):
            resets.append(message)

        await send(message)

    return send_message


async def _share(client: StrictClient, world: World) -> None:
    directory = world.root / 'shared'
    directory.mkdir(exist_ok=True)
    (directory / 'song.mp3').write_bytes(b'')
    await client.shares.add_directory(directory)
    await eventually(lambda: client.shares.stats().files == 1)
