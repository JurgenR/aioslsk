"""The distributed network between clients, over real connections"""

from __future__ import annotations

import asyncio

import pytest

from aioslsk._core.distributed import Distributed, Position
from aioslsk.events import SearchRequestReceived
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


async def join(server: MockServer, child: StrictClient, child_name: str, parent_name: str, place: Position) -> None:
    """Make one client the child of another"""
    await server.send_potential_parents(child_name, [parent_name])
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


async def _share(client: StrictClient, world: World) -> None:
    directory = world.root / 'shared'
    directory.mkdir(exist_ok=True)
    (directory / 'song.mp3').write_bytes(b'')
    await client.shares.add_directory(directory)
    await eventually(lambda: client.shares.stats().files == 1)
