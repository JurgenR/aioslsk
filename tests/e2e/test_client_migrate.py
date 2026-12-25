"""A client that goes on where version 1 was"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
import errno
import os
from pathlib import Path

import pytest
import pytest_asyncio

from aioslsk import ShareStatus
from aioslsk._core.shares import walk
from aioslsk._model.config import SharedDirectoryConfig, SharesConfig
from aioslsk._model.enums import TransferState
from aioslsk._store.shares_index import SharesIndex
from aioslsk._util.fileops import FileOps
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


@pytest.mark.parametrize('moved', [False, True])
async def test_a_download_after_an_import_that_crashed(
    world: World, moved: bool, monkeypatch: pytest.MonkeyPatch
):
    """Before the part got its new name, or before that was stored"""
    alice = await world.uploader()
    world.target.parent.mkdir()
    world.target.write_bytes(DATA[:RECEIVED])
    config = world.config('bob')
    cache = write_transfers(
        world.root / 'transfers',
        Transfer('alice', FILE, 'INCOMPLETE', filesize=len(DATA), local_path=world.target),
    )
    move = FileOps.replace

    def stop(self: FileOps, source: Path, candidate: Path) -> None:
        if moved:
            move(self, source, candidate)

        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(FileOps, 'replace', stop)
        with pytest.raises(RuntimeError, match='stopped'):
            await asyncio.to_thread(import_v1_data, config, transfers_cache=cache)

    if moved:
        await asyncio.to_thread(import_v1_data, config, transfers_cache=cache, force=True)

    bob = StrictClient(config)
    world.clients.append(bob)
    await bob.start()
    [transfer] = bob.transfers.list()
    snapshot = await finished(transfer.wait())

    assert [offer.offset for offer in alice.offers] == [RECEIVED]
    assert digest(snapshot.local_path.read_bytes()) == digest(DATA)  # type: ignore[attr-defined]


async def test_a_share_that_was_not_finished_is_scanned(world: World, monkeypatch: pytest.MonkeyPatch):
    """Also when the client does not scan at the start"""
    music = world.root / 'music'
    music.mkdir()
    for name in ('a', 'b'):
        (music / name).write_bytes(b'x')

    shares = SharesConfig((SharedDirectoryConfig(music),), scan_on_start=False)
    config = replace(world.config('carol'), shares=shares)
    cache = write_shares(world.root / 'shares_index', SharedDirectory(music, 'abcde', {'a': [], 'b': []}))

    def stop(self: SharesIndex, *args: object) -> None:
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(SharesIndex, 'store_files', stop)
        with pytest.raises(RuntimeError, match='stopped'):
            await asyncio.to_thread(import_v1_data, config, shares_cache=cache)

    carol = StrictClient(config)
    world.clients.append(carol)
    await carol.start()

    await eventually(lambda: carol.shares.stats().files == 2)
    assert carol.shares.directories[0].alias == '@@abcde'


async def test_a_share_with_a_folder_that_could_not_be_read(world: World, monkeypatch: pytest.MonkeyPatch):
    """The client finds what is in it, also when it does not scan at the start"""
    music = world.root / 'music'
    for name in ('a', 'b'):
        (music / name).mkdir(parents=True)
        (music / name / name).write_bytes(b'x')

    shares = SharesConfig((SharedDirectoryConfig(music),), scan_on_start=False)
    config = replace(world.config('carol'), shares=shares)
    cache = write_shares(world.root / 'shares_index', SharedDirectory(music, 'abcde', {'a/a': [], 'b/b': []}))
    read = walk._read

    def denied(path: Path) -> list[os.DirEntry[str]]:
        if path.name == 'b':
            raise PermissionError(errno.EACCES, 'denied')

        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(walk, '_read', denied)
        report = await asyncio.to_thread(import_v1_data, config, shares_cache=cache)

    assert report.files == 1
    carol = StrictClient(config)
    world.clients.append(carol)
    await carol.start()

    await eventually(lambda: carol.shares.stats().files == 2)
