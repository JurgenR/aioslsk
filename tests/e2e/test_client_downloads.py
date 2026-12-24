"""Downloading through a client, from a peer that is scripted

Two real clients log in to the mock server. One is the downloader under test,
the other uploads what the test gives it, over the real connections
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import hashlib
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from aioslsk import Client, ClientState, Config, Credentials, ShareStatus
from aioslsk._core.storage.memory import MemoryDownloadStorage
from aioslsk._model.config import (
    DownloadConfig,
    NetworkConfig,
    RetryPolicy,
    SharedDirectoryConfig,
    SharesConfig,
    TransferConfig,
)
from aioslsk._model.enums import OnExists, PeerConnectMode, TransferFailure, TransferState
from aioslsk.errors import (
    AioSlskError,
    ClientStoppedError,
    InvalidTransferOperation,
    TransferFailedError,
    TransferRemovedError,
)
from aioslsk.events import TransferAdded, TransferEvent, TransferStateChanged
from tests.e2e.mock.server import MockServer
from tests.e2e.scripted_uploader import ScriptedUploader
from tests.e2e.test_mock_server import free_port
from tests.waiting import eventually, let_the_loop_run

LOCALHOST = '127.0.0.1'
FILE = '@@music\\Artist\\Album\\01 - Track.flac'
DATA = bytes((i * 31 + i // 251) % 256 for i in range(300_000))
DEADLINE = 30


class StrictClient(Client):
    _strict = True


def digest(data: bytes | bytearray) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest_asyncio.fixture
async def mock_server() -> AsyncIterator[tuple[MockServer, int]]:
    port = free_port()
    server = MockServer(hostname=LOCALHOST, ports={port})
    await server.connect(start_serving=True)
    yield server, port
    await server.disconnect()


class World:
    def __init__(self, root: Path, port: int) -> None:
        self.root = root
        self.port = port
        self.clients: list[Client] = []

    def config(self, name: str, *, backoff: float = 0.05, root: bool = True) -> Config:
        return Config(
            Credentials(name, 'secret'),
            NetworkConfig(
                server_host=LOCALHOST,
                server_port=self.port,
                listening_port=0,
                obfuscated_port=0,
                upnp=False,
                connect_mode=PeerConnectMode.FALLBACK,
            ),
            data_dir=self.root / f'data-{name}',
            transfers=TransferConfig(
                download=DownloadConfig(directory=self.root / 'downloads' if root else None, min_free_space=0),
                retry=RetryPolicy(
                    initial_backoff=timedelta(seconds=backoff), max_backoff=timedelta(seconds=max(backoff, 1))
                ),
            ),
        )

    async def start(self, name: str, **kwargs: object) -> StrictClient:
        client = StrictClient(self.config(name), **kwargs)  # type: ignore[arg-type]
        self.clients.append(client)
        await client.start()
        return client

    async def uploader(self, **kwargs: object) -> ScriptedUploader:
        client = await self.start('alice')
        return ScriptedUploader(client, {FILE: DATA}, **kwargs)  # type: ignore[arg-type]

    @property
    def target(self) -> Path:
        return self.root / 'downloads' / '01 - Track.flac'


@pytest_asyncio.fixture
async def world(tmp_path: Path, mock_server: tuple[MockServer, int]) -> AsyncIterator[World]:
    world = World(tmp_path, mock_server[1])
    yield world
    for client in world.clients:
        await client.stop()


async def finished(transfer_wait: Awaitable[object]) -> object:
    async with asyncio.timeout(DEADLINE):
        return await transfer_wait


class TestDownload:
    async def test_a_download_arrives_whole(self, world: World):
        alice = await world.uploader()
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot.state is TransferState.COMPLETE  # type: ignore[attr-defined]
        assert digest(world.target.read_bytes()) == digest(DATA)
        assert snapshot.local_path == world.target  # type: ignore[attr-defined]
        assert snapshot.destination == world.target  # type: ignore[attr-defined]
        assert snapshot.bytes_transferred == len(DATA)  # type: ignore[attr-defined]
        assert alice.queued == [FILE]
        # What is left of the partial data goes after the download is complete
        await eventually(lambda: not list((world.root / 'downloads' / '.incomplete').iterdir()))

    async def test_a_download_in_a_shared_directory_is_shared(self, world: World):
        await world.uploader()
        downloads = world.root / 'downloads'
        downloads.mkdir()
        shares = SharesConfig((SharedDirectoryConfig(downloads),), scan_on_start=False)
        bob = StrictClient(replace(world.config('bob'), shares=shares))
        world.clients.append(bob)
        await bob.start()
        await eventually(lambda: bob.shares.directories[0].status is ShareStatus.READY)

        transfer = await bob.transfers.download('alice', FILE)
        await finished(transfer.wait())

        await eventually(lambda: bob.shares.stats().files == 1)
        file = await bob.shares.get_file('downloads\\01 - Track.flac')
        assert file is not None
        assert (file.local_path, file.size) == (world.target, len(DATA))

    async def test_the_events_tell_the_story(self, world: World):
        await world.uploader()
        bob = await world.start('bob')
        events: list[TransferEvent] = []
        bob.events.on(TransferEvent, events.append)

        transfer = await bob.transfers.download('alice', FILE)
        await finished(transfer.wait())
        await eventually(
            lambda: (
                events
                and getattr(events[-1], 'snapshot', None) is not None
                and events[-1].snapshot.state is TransferState.COMPLETE
            )
        )  # type: ignore[attr-defined]

        assert isinstance(events[0], TransferAdded)
        states = [e.snapshot.state for e in events if isinstance(e, TransferStateChanged)]
        assert states == [TransferState.CONNECTING, TransferState.TRANSFERRING, TransferState.COMPLETE]

    async def test_a_download_that_exists_is_returned(self, world: World):
        await world.uploader()
        bob = await world.start('bob')

        first = await bob.transfers.download('alice', FILE)
        second = await bob.transfers.download('alice', FILE)

        assert first == second
        assert len({first, second}) == 1
        assert bob.transfers.get(first.id) == first
        assert bob.transfers.list() == [first]
        await finished(first.wait())

    async def test_a_refusal_fails_the_transfer(self, world: World):
        await world.uploader(refuse='File not shared.')
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot.state is TransferState.FAILED  # type: ignore[attr-defined]
        assert snapshot.failure.reason is TransferFailure.FILE_NOT_SHARED  # type: ignore[attr-defined]
        with pytest.raises(TransferFailedError) as caught:
            await transfer.wait(raise_on_failure=True)
        assert caught.value.failure.reason is TransferFailure.FILE_NOT_SHARED
        assert caught.value.transfer_id == transfer.id

    async def test_a_download_in_a_folder_and_under_a_name(self, world: World):
        await world.uploader()
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE, directory='albums/one', filename='renamed.flac')
        snapshot = await finished(transfer.wait())

        expected = world.root / 'downloads' / 'albums' / 'one' / 'renamed.flac'
        assert snapshot.local_path == expected  # type: ignore[attr-defined]
        assert digest(expected.read_bytes()) == digest(DATA)

    async def test_a_cut_connection_is_resumed(self, world: World):
        alice = await world.uploader(cut_at=120_000)
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot.state is TransferState.COMPLETE  # type: ignore[attr-defined]
        assert digest(world.target.read_bytes()) == digest(DATA)
        assert [offer.offset for offer in alice.offers] == [0, 120_000]

    async def test_two_files_with_one_name_at_the_same_time(self, world: World):
        """v1 let the second one write into the file of the first"""
        other = FILE.replace('Album', 'Live')
        alice = await world.uploader(cut_at=120_000)
        alice.files[other] = DATA[::-1]
        bob = await world.start('bob')

        first, second = await asyncio.gather(
            bob.transfers.download('alice', FILE), bob.transfers.download('alice', other)
        )
        snapshots = [await finished(transfer.wait()) for transfer in (first, second)]

        paths = [snapshot.local_path for snapshot in snapshots]  # type: ignore[attr-defined]
        assert [digest(path.read_bytes()) for path in paths] == [digest(DATA), digest(DATA[::-1])]
        assert {path.name for path in paths} == {'01 - Track.flac', '01 - Track (1).flac'}

    async def test_a_file_that_is_there_is_replaced(self, world: World):
        await world.uploader()
        world.target.parent.mkdir()
        world.target.write_bytes(b'an older one')
        config = world.config('bob')
        download = replace(config.transfers.download, on_exists=OnExists.OVERWRITE)
        bob = StrictClient(replace(config, transfers=replace(config.transfers, download=download)))
        world.clients.append(bob)
        await bob.start()

        snapshot = await finished((await bob.transfers.download('alice', FILE)).wait())

        assert snapshot.local_path == world.target  # type: ignore[attr-defined]
        assert digest(world.target.read_bytes()) == digest(DATA)

    async def test_a_restart_downloads_the_file_again(self, world: World):
        alice = await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE)
        await finished(transfer.wait())

        await transfer.restart()
        await transfer.set_destination(filename='again.flac')
        snapshot = await finished(transfer.wait())

        again = world.root / 'downloads' / 'again.flac'
        assert snapshot.local_path == again  # type: ignore[attr-defined]
        assert digest(again.read_bytes()) == digest(world.target.read_bytes()) == digest(DATA)
        assert [offer.offset for offer in alice.offers] == [0, 0]

    async def test_a_file_that_is_there_is_skipped(self, world: World):
        alice = await world.uploader()
        world.target.parent.mkdir()
        world.target.write_bytes(DATA)
        config = world.config('bob')
        download = replace(config.transfers.download, skip_existing=True)
        bob = StrictClient(replace(config, transfers=replace(config.transfers, download=download)))
        world.clients.append(bob)
        await bob.start()

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot.local_path == world.target  # type: ignore[attr-defined]
        await eventually(lambda: alice.offers and alice.offers[0].reply is not None)
        assert (alice.offers[0].reply.allowed, alice.offers[0].offset) == (False, None)  # type: ignore[union-attr]
        assert [path.name for path in world.target.parent.iterdir() if path.is_file()] == [world.target.name]


class TestReading:
    async def test_a_file_is_read_while_it_arrives(self, world: World):
        """Through the queue, a cut connection, the retry and the move"""
        alice = await world.uploader(cut_at=120_000)
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE, paused=True)
        received = bytearray()

        async def play() -> None:
            async for chunk in transfer.iter_bytes():
                received.extend(chunk)

        playing = asyncio.ensure_future(play())
        await let_the_loop_run()
        await transfer.resume()
        await finished(playing)

        assert digest(received) == digest(DATA)
        assert [offer.offset for offer in alice.offers] == [0, 120_000]
        await finished(transfer.wait())

    async def test_a_part_of_a_finished_file(self, world: World):
        """What a browser asks with ``Range: bytes=1000-1999``"""
        await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE)
        await finished(transfer.wait())

        part = b''.join([chunk async for chunk in transfer.iter_bytes(1000, 2000, chunk_size=300)])

        assert part == DATA[1000:2000]

    async def test_after_a_restart_of_the_client(self, world: World):
        """What an earlier run received is read, and then what this one does"""
        alice = await world.uploader(cut_at=120_000)
        # The next try is an hour away, so the client stops before it
        config = world.config('bob', backoff=3600)
        first = StrictClient(config)
        world.clients.append(first)
        await first.start()
        transfer = await first.transfers.download('alice', FILE)
        await eventually(lambda: alice.offers and transfer.snapshot().bytes_transferred == 120_000)
        await eventually(lambda: transfer.state is TransferState.QUEUED)
        await transfer.pause()
        await first.stop()

        second = StrictClient(config)
        world.clients.append(second)
        await second.start()
        again = second.transfers.get(transfer.id)
        assert again is not None
        async with again.open_reader() as reader:
            assert (reader.size, reader.available) == (len(DATA), 120_000)
            received = bytearray(await reader.read(50_000))
            await again.resume()
            async with asyncio.timeout(DEADLINE):
                while chunk := await reader.read():
                    received.extend(chunk)

        assert digest(received) == digest(DATA)
        await finished(again.wait())

    async def test_a_stop_ends_a_reader(self, world: World):
        bob = await world.start('bob')
        transfer = await bob.transfers.download('nobody', FILE)
        reading = asyncio.ensure_future(transfer.open_reader().read())
        await let_the_loop_run()

        await bob.stop()

        with pytest.raises(ClientStoppedError):
            await reading


class TestHandle:
    async def test_a_removed_transfer_says_so(self, world: World):
        await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE, paused=True)
        assert transfer.state is TransferState.PAUSED

        await transfer.remove()

        with pytest.raises(TransferRemovedError):
            transfer.snapshot()
        with pytest.raises(TransferRemovedError):
            await transfer.wait()
        assert bob.transfers.get(transfer.id) is None

    async def test_a_completed_download_cannot_be_aborted_and_its_file_stays(self, world: World):
        await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE)
        await finished(transfer.wait())

        with pytest.raises(InvalidTransferOperation):
            await transfer.abort()
        await transfer.remove()

        assert world.target.exists()

    async def test_a_paused_download_does_not_start_until_it_is_resumed(self, world: World):
        alice = await world.uploader()
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE, paused=True)
        # Once the server told us that alice is online, a queued download would have been asked for
        await eventually(lambda: bob._run.users.status('alice') is not None)
        assert alice.queued == []
        await transfer.resume()
        snapshot = await finished(transfer.wait())

        assert snapshot.state is TransferState.COMPLETE  # type: ignore[attr-defined]

    async def test_a_stopped_client_refuses_and_a_handle_reads(self, world: World):
        await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE, paused=True)

        await bob.stop()

        assert transfer.state is TransferState.PAUSED
        with pytest.raises(ClientStoppedError):
            await transfer.resume()
        with pytest.raises(ClientStoppedError):
            await bob.transfers.download('alice', FILE)


class TestRestart:
    async def test_a_handle_reads_after_a_start_that_failed_to_open(self, world: World):
        bob = await world.start('bob')
        transfer = await bob.transfers.download('nobody', FILE)
        config = bob.config
        await bob.stop()
        not_a_directory = world.root / 'file'
        not_a_directory.write_bytes(b'')

        await bob.update_config(replace(config, data_dir=not_a_directory))
        with pytest.raises((AioSlskError, OSError)):
            await bob.start()

        assert transfer.state is TransferState.QUEUED
        await bob.update_config(config)
        await bob.start()
        assert transfer.state is TransferState.QUEUED

    async def test_a_handle_is_not_found_in_another_database(self, world: World):
        bob = await world.start('bob')
        transfer = await bob.transfers.download('nobody', FILE)
        await bob.stop()

        await bob.update_config(replace(bob.config, data_dir=world.root / 'elsewhere'))
        await bob.start()

        with pytest.raises(TransferRemovedError):
            _ = transfer.state
        with pytest.raises(TransferRemovedError):
            await transfer.pause()

    async def test_a_download_goes_on_after_the_client_started_again(self, world: World):
        alice = await world.uploader(cut_at=120_000)
        # A long delay: the cut download waits, so it is stopped while it waits
        bob = StrictClient(world.config('bob', backoff=600))
        world.clients.append(bob)
        await bob.start()
        transfer = await bob.transfers.download('alice', FILE)
        await eventually(lambda: alice.offers and alice.offers[0].sent == 120_000)
        await eventually(lambda: transfer.snapshot().retry.next_attempt_at is not None)  # type: ignore[union-attr]
        assert transfer.state is TransferState.QUEUED
        partial = transfer.snapshot().incomplete_path
        assert partial is not None

        await bob.stop()
        await bob.start()

        again = bob.transfers.get(transfer.id)
        assert again == transfer
        assert again is not None and again.state is TransferState.QUEUED
        await again.pause()
        await again.resume()
        snapshot = await finished(again.wait())

        assert snapshot.state is TransferState.COMPLETE  # type: ignore[attr-defined]
        assert alice.offers[1].offset == 120_000
        assert digest(world.target.read_bytes()) == digest(DATA)


class TestWithoutADownloadDirectory:
    async def test_an_absolute_destination_is_enough(self, world: World):
        await world.uploader()
        bob = StrictClient(world.config('bob', root=False))
        world.clients.append(bob)
        await bob.start()
        music = world.root / 'music'

        transfer = await bob.transfers.download('alice', FILE, directory=music)
        assert transfer.snapshot().destination == music / '01 - Track.flac'
        snapshot = await finished(transfer.wait())

        assert snapshot.state is TransferState.COMPLETE  # type: ignore[attr-defined]
        assert digest((music / '01 - Track.flac').read_bytes()) == digest(DATA)
        await eventually(lambda: not list((music / '.incomplete').iterdir()))


class GatedStorage(MemoryDownloadStorage):
    """A storage whose discard waits to be let go"""

    def __init__(self) -> None:
        super().__init__()
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def discard(self, transfer, log):  # type: ignore[no-untyped-def]
        self.reached.set()
        await self.release.wait()
        await super().discard(transfer, log)


class TestStopWhileTheApplicationIsBusy:
    async def test_the_client_waits_for_an_abort_that_is_under_way(self, world: World):
        storage = GatedStorage()
        client = StrictClient(world.config('bob'), download_storage=storage)
        world.clients.append(client)
        await client.start()
        transfer = await client.transfers.download('alice', FILE, paused=True)

        aborting = asyncio.ensure_future(transfer.abort())
        await eventually(lambda: storage.reached.is_set() or aborting.done())
        stopping = asyncio.ensure_future(client.stop())
        await let_the_loop_run(200)
        assert not stopping.done()

        storage.release.set()
        await aborting
        await stopping

        assert transfer.state is TransferState.ABORTED
        assert client.state is ClientState.STOPPED

    async def test_an_operation_after_stop_is_refused(self, world: World):
        client = await world.start('bob')
        transfer = await client.transfers.download('alice', FILE, paused=True)
        await client.stop()

        with pytest.raises(ClientStoppedError):
            await transfer.abort()
