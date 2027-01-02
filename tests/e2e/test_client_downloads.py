"""Downloading through a client, from a peer that is scripted

Two real clients log in to the mock server. One is the downloader under test,
the other uploads what the test gives it, over the real connections
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dirty_equals import IsDatetime, IsInstance, IsNow, IsOneOf, IsPositiveInt, IsStr
import pytest
import pytest_asyncio

from aioslsk import (
    AttemptStep,
    Client,
    ClientState,
    Config,
    Credentials,
    FailureInfo,
    QueueInfo,
    QueueLocation,
    QueueWait,
    RetryInfo,
    ShareStatus,
    TransferDirection,
    TransferSnapshot,
)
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
from aioslsk.events import TransferAdded, TransferEvent, TransferRemoved, TransferStateChanged, TransfersProgressed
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


@asynccontextmanager
async def cannot_be_reached(server: MockServer, *usernames: str) -> AsyncIterator[None]:
    """The server gives a port of these users that nobody listens on

    Two users who both cannot be reached cannot connect to each other: the
    server asks the other one to connect when a direct connection fails
    """
    users = [server.find_peer_by_name(username).user for username in usernames]
    # A client tells its port after it is logged in
    await eventually(lambda: all(user.port for user in users))
    ports = [user.port for user in users]
    # Not one that is taken without listening: macOS does not refuse a
    # connection to that, it takes until the time is up
    for user in users:
        user.port = free_port()

    try:
        yield

    finally:
        for user, port in zip(users, ports, strict=True):
            user.port = port


async def finished(transfer_wait: Awaitable[Any]) -> Any:
    async with asyncio.timeout(DEADLINE):
        return await transfer_wait


class TestDownload:
    async def test_a_download_arrives_whole(self, world: World):
        alice = await world.uploader()
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert snapshot.created_at <= snapshot.started_at <= snapshot.finished_at
        assert digest(world.target.read_bytes()) == digest(DATA)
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
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        await eventually(lambda: bob.shares.stats().files == 1)
        file = await bob.shares.get_file('downloads\\01 - Track.flac')
        assert file is not None
        assert (file.local_path, file.size) == (world.target, len(DATA))

    async def test_the_events_tell_the_story(self, world: World):
        await world.uploader()
        bob = await world.start('bob')
        events: list[TransferEvent] = []

        def keep(event: TransferEvent) -> None:
            # How many there are depends on how long the download takes
            if not isinstance(event, TransfersProgressed):
                events.append(event)

        bob.events.on(TransferEvent, keep)

        transfer = await bob.transfers.download('alice', FILE)
        await finished(transfer.wait())
        await eventually(lambda: len(events) == 4)

        added, connecting, transferring, complete = events
        assert isinstance(added, TransferAdded)
        assert added.snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.QUEUED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=None, remote_reason=None),
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
        assert isinstance(connecting, TransferStateChanged)
        assert connecting.previous is TransferState.QUEUED
        assert connecting.snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.CONNECTING,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=AttemptStep.NEGOTIATING,
        )
        assert isinstance(transferring, TransferStateChanged)
        assert transferring.previous is TransferState.CONNECTING
        assert transferring.snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.TRANSFERRING,
            size=len(DATA),
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=IsInstance(Path),
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=None,
            connecting_step=AttemptStep.TRANSFERRING,
        )
        assert transferring.snapshot.incomplete_path.parent == world.target.parent / '.incomplete'
        assert transferring.snapshot.incomplete_path.name.endswith(world.target.name)
        assert isinstance(complete, TransferStateChanged)
        assert complete.previous is TransferState.TRANSFERRING
        assert complete.snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

    async def test_a_download_that_exists_is_returned(self, world: World):
        await world.uploader()
        bob = await world.start('bob')

        first = await bob.transfers.download('alice', FILE)
        second = await bob.transfers.download('alice', FILE)

        assert first == second
        assert len({first, second}) == 1
        assert bob.transfers.get(first.id) == first
        assert bob.transfers.list() == [first]
        snapshot = await finished(first.wait())
        assert (
            snapshot
            == second.snapshot()
            == TransferSnapshot(
                id=IsPositiveInt,
                direction=TransferDirection.DOWNLOAD,
                username='alice',
                remote_path=FILE,
                state=TransferState.COMPLETE,
                size=len(DATA),
                bytes_transferred=len(DATA),
                speed=0.0,
                destination=world.target,
                incomplete_path=None,
                local_path=world.target,
                queue=None,
                retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
                failure=None,
                created_at=IsNow(tz=UTC, delta=60),
                started_at=IsNow(tz=UTC, delta=60),
                finished_at=IsNow(tz=UTC, delta=60),
                connecting_step=None,
            )
        )

    @pytest.mark.parametrize(
        ('reason', 'failure'),
        [
            ('File not shared.', TransferFailure.FILE_NOT_SHARED),
            ('File read error.', TransferFailure.REMOTE_READ_ERROR),
            ('Banned', TransferFailure.REMOTE_REJECTED),
        ],
    )
    async def test_a_refusal_fails_the_transfer(self, world: World, reason: str, failure: TransferFailure):
        await world.uploader(refuse=reason)
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.FAILED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=FailureInfo(failure, remote_reason=reason, message=f'the peer refused : {reason}'),
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        with pytest.raises(TransferFailedError) as caught:
            await transfer.wait(raise_on_failure=True)
        assert caught.value.failure == FailureInfo(
            failure, remote_reason=reason, message=f'the peer refused : {reason}'
        )
        assert caught.value.transfer_id == transfer.id

    async def test_a_download_in_a_folder_and_under_a_name(self, world: World):
        await world.uploader()
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE, directory='albums/one', filename='renamed.flac')
        snapshot = await finished(transfer.wait())

        expected = world.root / 'downloads' / 'albums' / 'one' / 'renamed.flac'
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=expected,
            incomplete_path=None,
            local_path=expected,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert digest(expected.read_bytes()) == digest(DATA)

    async def test_a_cut_connection_is_resumed(self, world: World):
        alice = await world.uploader(cut_at=120_000)
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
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

        numbered = world.target.with_name('01 - Track (1).flac')
        for snapshot, remote_path in zip(snapshots, (FILE, other), strict=True):
            assert snapshot == TransferSnapshot(
                id=IsPositiveInt,
                direction=TransferDirection.DOWNLOAD,
                username='alice',
                remote_path=remote_path,
                state=TransferState.COMPLETE,
                size=len(DATA),
                bytes_transferred=len(DATA),
                speed=0.0,
                destination=world.target,
                incomplete_path=None,
                local_path=IsOneOf(world.target, numbered),
                queue=None,
                retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
                failure=None,
                created_at=IsNow(tz=UTC, delta=60),
                started_at=IsNow(tz=UTC, delta=60),
                finished_at=IsNow(tz=UTC, delta=60),
                connecting_step=None,
            )

        paths = [snapshot.local_path for snapshot in snapshots]
        assert [digest(path.read_bytes()) for path in paths] == [digest(DATA), digest(DATA[::-1])]
        assert set(paths) == {world.target, numbered}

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

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert digest(world.target.read_bytes()) == digest(DATA)

    async def test_a_restart_downloads_the_file_again(self, world: World):
        alice = await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE)
        first = await finished(transfer.wait())
        assert first == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

        await transfer.restart()
        await transfer.set_destination(filename='again.flac')
        snapshot = await finished(transfer.wait())

        again = world.root / 'downloads' / 'again.flac'
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=again,
            incomplete_path=None,
            local_path=again,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert (snapshot.id, snapshot.created_at) == (first.id, first.created_at)
        assert first.finished_at <= snapshot.started_at <= snapshot.finished_at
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

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        await eventually(lambda: alice.offers and alice.offers[0].reply is not None)
        assert (alice.offers[0].reply.allowed, alice.offers[0].offset) == (False, None)  # type: ignore[union-attr]
        assert [path.name for path in world.target.parent.iterdir() if path.is_file()] == [world.target.name]


class TestWaitingAndFailing:
    async def test_a_user_who_is_not_there_yet(self, world: World):
        alice = await world.uploader()
        await alice.client.stop()
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE)
        await eventually(lambda: transfer.snapshot().queue.waiting_for is not None)
        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.QUEUED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=QueueWait.PEER_ONLINE, remote_reason=None),
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
        await alice.client.start()
        ScriptedUploader(alice.client, {FILE: DATA})

        snapshot = await finished(transfer.wait())
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

    async def test_a_user_who_is_online_and_cannot_be_reached(self, world: World, mock_server: tuple[MockServer, int]):
        alice = await world.uploader()
        bob = StrictClient(world.config('bob', backoff=3600))
        world.clients.append(bob)
        await bob.start()

        async with cannot_be_reached(mock_server[0], 'alice', 'bob'):
            transfer = await bob.transfers.download('alice', FILE)
            await eventually(lambda: transfer.snapshot().retry.attempts)

        in_an_hour = datetime.now(UTC) + timedelta(hours=1)
        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.QUEUED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=QueueWait.RETRY, remote_reason=None),
            retry=RetryInfo(
                attempts=1,
                next_attempt_at=IsDatetime(approx=in_an_hour, delta=timedelta(minutes=13)),
                last_failure=TransferFailure.CONNECTION_FAILED,
            ),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
        assert alice.queued == []

    async def test_a_user_who_can_be_reached_again(self, world: World, mock_server: tuple[MockServer, int]):
        alice = await world.uploader()
        bob = await world.start('bob')

        async with cannot_be_reached(mock_server[0], 'alice', 'bob'):
            transfer = await bob.transfers.download('alice', FILE)
            await eventually(lambda: transfer.snapshot().retry.attempts)
            assert alice.queued == []

        snapshot = await finished(transfer.wait())
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert digest(world.target.read_bytes()) == digest(DATA)
        assert alice.queued == [FILE]

    async def test_a_user_who_cannot_be_reached_too_often(self, world: World, mock_server: tuple[MockServer, int]):
        alice = await world.uploader()
        config = world.config('bob')
        retry = replace(config.transfers.retry, max_failures_without_progress=2)
        bob = StrictClient(replace(config, transfers=replace(config.transfers, retry=retry)))
        world.clients.append(bob)
        await bob.start()

        async with cannot_be_reached(mock_server[0], 'alice', 'bob'):
            transfer = await bob.transfers.download('alice', FILE)
            snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.FAILED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=2, next_attempt_at=None, last_failure=TransferFailure.CONNECTION_FAILED),
            failure=FailureInfo(
                TransferFailure.ATTEMPTS_EXHAUSTED,
                remote_reason=None,
                message='2 failures without progress, the last : connection_failed',
            ),
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert alice.queued == []

    async def test_a_download_that_fails_too_often(self, world: World):
        await world.uploader(cut_at=0)
        config = world.config('bob')
        retry = replace(config.transfers.retry, max_failures_without_progress=1)
        bob = StrictClient(replace(config, transfers=replace(config.transfers, retry=retry)))
        world.clients.append(bob)
        await bob.start()

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.FAILED,
            size=len(DATA),
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=IsInstance(Path),
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=1, next_attempt_at=None, last_failure=TransferFailure.INTERRUPTED),
            failure=FailureInfo(
                TransferFailure.ATTEMPTS_EXHAUSTED,
                remote_reason=None,
                message='1 failures without progress, the last : interrupted',
            ),
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

    async def test_a_disk_that_is_too_full(self, world: World):
        alice = await world.uploader()
        config = world.config('bob')
        download = replace(config.transfers.download, min_free_space=2**60)
        bob = StrictClient(replace(config, transfers=replace(config.transfers, download=download)))
        world.clients.append(bob)
        await bob.start()

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.FAILED,
            size=len(DATA),
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=FailureInfo(TransferFailure.INSUFFICIENT_SPACE, remote_reason=None, message=IsStr(min_length=1)),
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert [offer.offset for offer in alice.offers] == [None]

    async def test_a_download_directory_that_cannot_be_made(self, world: World):
        await world.uploader()
        # A file has its name
        world.target.parent.write_bytes(b'')
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.FAILED,
            size=len(DATA),
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=FailureInfo(TransferFailure.LOCAL_IO_ERROR, remote_reason=None, message=IsStr(min_length=1)),
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

        world.target.parent.unlink()
        await transfer.resume()
        snapshot = await finished(transfer.wait())
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert digest(world.target.read_bytes()) == digest(DATA)

    async def test_a_file_that_got_another_size(self, world: World):
        """What was received is of the old file, so it starts at the beginning"""
        alice = await world.uploader(cut_at=120_000)
        bob = StrictClient(world.config('bob', backoff=3600))
        world.clients.append(bob)
        await bob.start()
        transfer = await bob.transfers.download('alice', FILE)
        await eventually(lambda: transfer.snapshot().retry.last_failure is not None)
        changed = DATA[::-1][:200_000]
        alice.files[FILE] = changed
        await transfer.pause()
        await transfer.resume()

        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(changed),
            bytes_transferred=len(changed),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert digest(world.target.read_bytes()) == digest(changed)
        assert [offer.offset for offer in alice.offers] == [0, 0]

    async def test_another_destination_while_it_is_paused(self, world: World):
        await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE, paused=True)

        await transfer.set_destination(directory='albums', filename='renamed.flac')

        expected = world.root / 'downloads' / 'albums' / 'renamed.flac'
        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.PAUSED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=expected,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
        await transfer.resume()
        snapshot = await finished(transfer.wait())
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=expected,
            incomplete_path=None,
            local_path=expected,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert digest(expected.read_bytes()) == digest(DATA)

    async def test_a_download_that_is_kept_in_memory(self, world: World):
        await world.uploader()
        bob = StrictClient(world.config('bob', root=False), download_storage=MemoryDownloadStorage())
        world.clients.append(bob)
        await bob.start()

        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        # There is no file on the disk
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=None,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert digest(b''.join([chunk async for chunk in transfer.iter_bytes()])) == digest(DATA)

    async def test_partial_data_that_was_deleted_while_the_client_was_stopped(self, world: World):
        """The disk decides where it goes on, and not what is stored"""
        alice = await world.uploader(cut_at=120_000)
        bob = StrictClient(world.config('bob', backoff=3600))
        world.clients.append(bob)
        await bob.start()
        transfer = await bob.transfers.download('alice', FILE)
        await eventually(lambda: transfer.snapshot().retry.last_failure is not None)
        await transfer.pause()
        await bob.stop()
        transfer.snapshot().incomplete_path.unlink()

        await bob.start()
        await transfer.resume()
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert digest(world.target.read_bytes()) == digest(DATA)
        assert [offer.offset for offer in alice.offers] == [0, 0]

    async def test_what_was_in_memory_is_gone_after_a_restart(self, world: World):
        alice = await world.uploader(cut_at=120_000)
        config = world.config('bob', backoff=3600, root=False)
        first = StrictClient(config, download_storage=MemoryDownloadStorage())
        world.clients.append(first)
        await first.start()
        transfer = await first.transfers.download('alice', FILE)
        await eventually(lambda: transfer.snapshot().retry.last_failure is not None)
        assert transfer.snapshot().bytes_transferred == 120_000
        await transfer.pause()
        await first.stop()

        second = StrictClient(config, download_storage=MemoryDownloadStorage())
        world.clients.append(second)
        await second.start()
        again = second.transfers.get(transfer.id)

        assert again is not None
        assert again.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.PAUSED,
            size=len(DATA),
            bytes_transferred=0,
            speed=0.0,
            destination=None,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=TransferFailure.INTERRUPTED),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=None,
            connecting_step=None,
        )
        await again.resume()
        snapshot = await finished(again.wait())
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=None,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert [offer.offset for offer in alice.offers] == [0, 0]


class TestReading:
    async def test_a_file_is_read_while_it_arrives(self, world: World):
        """Through the queue, a cut connection, the retry and the move"""
        alice = await world.uploader(cut_at=120_000)
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE, paused=True)
        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.PAUSED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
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
        snapshot = await finished(transfer.wait())
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

    async def test_a_part_of_a_finished_file(self, world: World):
        """What a browser asks with ``Range: bytes=1000-1999``"""
        await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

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
        in_an_hour = datetime.now(UTC) + timedelta(hours=1)
        waiting = transfer.snapshot()
        assert waiting == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.QUEUED,
            size=len(DATA),
            bytes_transferred=120_000,
            speed=0.0,
            destination=world.target,
            incomplete_path=IsInstance(Path),
            local_path=None,
            queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=QueueWait.RETRY, remote_reason=None),
            retry=RetryInfo(
                attempts=0,
                next_attempt_at=IsDatetime(approx=in_an_hour, delta=timedelta(minutes=13)),
                last_failure=TransferFailure.INTERRUPTED,
            ),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=None,
            connecting_step=None,
        )
        assert waiting.incomplete_path.parent == world.target.parent / '.incomplete'
        assert waiting.incomplete_path.name.endswith(world.target.name)
        await transfer.pause()
        paused = transfer.snapshot()
        assert paused == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.PAUSED,
            size=len(DATA),
            bytes_transferred=120_000,
            speed=0.0,
            destination=world.target,
            incomplete_path=waiting.incomplete_path,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=TransferFailure.INTERRUPTED),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=None,
            connecting_step=None,
        )
        await first.stop()

        second = StrictClient(config)
        world.clients.append(second)
        await second.start()
        again = second.transfers.get(transfer.id)
        assert again is not None
        assert again.snapshot() == paused
        async with again.open_reader() as reader:
            assert (reader.size, reader.available) == (len(DATA), 120_000)
            received = bytearray(await reader.read(50_000))
            await again.resume()
            async with asyncio.timeout(DEADLINE):
                while chunk := await reader.read():
                    received.extend(chunk)

        assert digest(received) == digest(DATA)
        snapshot = await finished(again.wait())
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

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
        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.PAUSED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
        removed: list[TransferRemoved] = []
        bob.events.on(TransferRemoved, removed.append)

        await transfer.remove()

        await eventually(lambda: removed)
        [event] = removed
        # One that is not over is aborted first
        assert event.transfer_id == transfer.id
        assert event.snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.ABORTED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

        with pytest.raises(TransferRemovedError):
            transfer.snapshot()
        with pytest.raises(TransferRemovedError):
            await transfer.wait()
        assert bob.transfers.get(transfer.id) is None

    async def test_a_completed_download_cannot_be_aborted_and_its_file_stays(self, world: World):
        await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE)
        snapshot = await finished(transfer.wait())

        with pytest.raises(InvalidTransferOperation):
            await transfer.abort()
        assert (
            transfer.snapshot()
            == snapshot
            == TransferSnapshot(
                id=IsPositiveInt,
                direction=TransferDirection.DOWNLOAD,
                username='alice',
                remote_path=FILE,
                state=TransferState.COMPLETE,
                size=len(DATA),
                bytes_transferred=len(DATA),
                speed=0.0,
                destination=world.target,
                incomplete_path=None,
                local_path=world.target,
                queue=None,
                retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
                failure=None,
                created_at=IsNow(tz=UTC, delta=60),
                started_at=IsNow(tz=UTC, delta=60),
                finished_at=IsNow(tz=UTC, delta=60),
                connecting_step=None,
            )
        )
        await transfer.remove()

        assert world.target.exists()

    async def test_a_paused_download_does_not_start_until_it_is_resumed(self, world: World):
        alice = await world.uploader()
        bob = await world.start('bob')

        transfer = await bob.transfers.download('alice', FILE, paused=True)
        # Once the server told us that alice is online, a queued download would have been asked for
        await eventually(lambda: bob._run.users.status('alice') is not None)
        assert alice.queued == []
        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.PAUSED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
        await transfer.resume()
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )

    async def test_a_stopped_client_refuses_and_a_handle_reads(self, world: World):
        await world.uploader()
        bob = await world.start('bob')
        transfer = await bob.transfers.download('alice', FILE, paused=True)

        await bob.stop()

        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.PAUSED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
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

        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='nobody',
            remote_path=FILE,
            state=TransferState.QUEUED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=None, remote_reason=None),
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
        await bob.update_config(config)
        await bob.start()
        await eventually(lambda: transfer.snapshot().queue.waiting_for is not None)
        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='nobody',
            remote_path=FILE,
            state=TransferState.QUEUED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=QueueWait.PEER_ONLINE, remote_reason=None),
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )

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
        in_ten_minutes = datetime.now(UTC) + timedelta(minutes=10)
        waiting = transfer.snapshot()
        assert waiting == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.QUEUED,
            size=len(DATA),
            bytes_transferred=120_000,
            speed=0.0,
            destination=world.target,
            incomplete_path=IsInstance(Path),
            local_path=None,
            queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=QueueWait.RETRY, remote_reason=None),
            retry=RetryInfo(
                attempts=0,
                next_attempt_at=IsDatetime(approx=in_ten_minutes, delta=timedelta(minutes=3)),
                last_failure=TransferFailure.INTERRUPTED,
            ),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=None,
            connecting_step=None,
        )
        assert waiting.incomplete_path.parent == world.target.parent / '.incomplete'
        assert waiting.incomplete_path.name.endswith(world.target.name)

        await bob.stop()
        await bob.start()

        again = bob.transfers.get(transfer.id)
        assert again == transfer
        assert again is not None and again.state is TransferState.QUEUED
        await again.pause()
        await again.resume()
        snapshot = await finished(again.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=world.target,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert (snapshot.id, snapshot.created_at, snapshot.started_at) == (
            waiting.id,
            waiting.created_at,
            waiting.started_at,
        )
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
        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.QUEUED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=music / '01 - Track.flac',
            incomplete_path=None,
            local_path=None,
            queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=None, remote_reason=None),
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
        snapshot = await finished(transfer.wait())

        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=music / '01 - Track.flac',
            incomplete_path=None,
            local_path=music / '01 - Track.flac',
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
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

        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.ABORTED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        assert client.state is ClientState.STOPPED

    async def test_an_operation_after_stop_is_refused(self, world: World):
        client = await world.start('bob')
        transfer = await client.transfers.download('alice', FILE, paused=True)
        await client.stop()

        with pytest.raises(ClientStoppedError):
            await transfer.abort()
        assert transfer.snapshot() == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=FILE,
            state=TransferState.PAUSED,
            size=None,
            bytes_transferred=0,
            speed=0.0,
            destination=world.target,
            incomplete_path=None,
            local_path=None,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=None,
            finished_at=None,
            connecting_step=None,
        )
