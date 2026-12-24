"""A client that goes on where version 1 was"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest_asyncio

from aioslsk import ShareStatus
from aioslsk._model.config import SharedDirectoryConfig, SharesConfig
from aioslsk._model.enums import TransferState
from aioslsk.migrate import import_v1_data
from tests.e2e.mock.server import MockServer
from tests.e2e.test_client_downloads import DATA, FILE, StrictClient, World, digest, finished
from tests.e2e.test_mock_server import free_port
from tests.unit.migrate.v1_caches import SharedDirectory, Transfer, write_shares, write_transfers
from tests.waiting import eventually

RECEIVED = 120_000


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    port = free_port()
    server = MockServer(hostname='127.0.0.1', ports={port})
    await server.connect(start_serving=True)
    world = World(tmp_path, port)
    yield world
    for client in world.clients:
        await client.stop()

    await server.disconnect()


async def test_a_download_goes_on_where_version_1_was(world: World):
    alice = await world.uploader()
    world.target.parent.mkdir()
    world.target.write_bytes(DATA[:RECEIVED])
    # Shared as well, nobody may see the part as a file
    shares = SharesConfig((SharedDirectoryConfig(world.target.parent),))
    config = replace(world.config('bob'), shares=shares)
    cache = write_transfers(
        world.root / 'transfers',
        Transfer('alice', FILE, 'INCOMPLETE', filesize=len(DATA), bytes_transfered=1, local_path=world.target),
    )

    report = await asyncio.to_thread(import_v1_data, config, transfers_cache=cache)
    bob = StrictClient(config)
    world.clients.append(bob)
    await bob.start()
    [transfer] = bob.transfers.list()
    snapshot = await finished(transfer.wait())

    assert report.resumed == 1
    assert snapshot.state is TransferState.COMPLETE  # type: ignore[attr-defined]
    assert snapshot.local_path == world.target  # type: ignore[attr-defined]
    assert digest(world.target.read_bytes()) == digest(DATA)
    assert [offer.offset for offer in alice.offers] == [RECEIVED]


async def test_others_get_a_file_by_the_name_of_version_1(world: World):
    """Without a scan: what they have in their queues starts with the alias"""
    music = world.root / 'music'
    (music / 'Album').mkdir(parents=True)
    (music / 'Album' / 'song.flac').write_bytes(DATA)
    shares = SharesConfig((SharedDirectoryConfig(music),), scan_on_start=False)
    config = replace(world.config('carol'), shares=shares)
    cache = write_shares(
        world.root / 'shares_index',
        SharedDirectory(music, 'abcde', {'Album/song.flac': [(1, 200), (4, 44100), (5, 16)]}),
    )

    await asyncio.to_thread(import_v1_data, config, shares_cache=cache)
    carol = StrictClient(config)
    world.clients.append(carol)
    await carol.start()
    await eventually(lambda: carol.shares.stats().files == 1)
    assert carol.shares.directories[0].status is not ShareStatus.UNAVAILABLE
    bob = await world.start('bob')

    transfer = await bob.transfers.download('carol', '@@abcde\\Album\\song.flac')
    snapshot = await finished(transfer.wait())

    assert digest(snapshot.local_path.read_bytes()) == digest(DATA)  # type: ignore[attr-defined]
    [found] = (await carol.shares.search('song')).files
    assert (found.remote_path, found.attributes.duration) == ('@@abcde\\Album\\song.flac', 200)
