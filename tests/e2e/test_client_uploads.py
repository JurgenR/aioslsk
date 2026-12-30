"""Files that go from one real client to another"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sys

from dirty_equals import IsDatetime, IsInstance, IsInt, IsNow, IsPositiveFloat, IsPositiveInt
import pytest

from aioslsk import (
    AttemptStep,
    BlockFlag,
    Client,
    Config,
    FailureInfo,
    QueueInfo,
    QueueLocation,
    QueueWait,
    RetryInfo,
    TransferDirection,
    TransferFailure,
    TransferSnapshot,
    TransferState,
)
from aioslsk.config import LimitsConfig, RetryPolicy, SharedDirectoryConfig, SharesConfig, UsersConfig
from aioslsk.events import TransferAdded, TransfersProgressed, TransferStateChanged
from aioslsk.hooks import Allow, Reject, RejectReason, UploadRequest
from aioslsk.protocol import messages as m
from tests.e2e.mock.server import MockServer
from tests.e2e.test_client_downloads import (  # ruff: ignore[unused-import]
    DATA,
    StrictClient,
    World,
    cannot_be_reached,
    digest,
    finished,
    mock_server,
    world,
)
from tests.waiting import eventually, let_the_loop_run

S = TransferState
UP = TransferDirection.UPLOAD
SONG = 'Music\\song.flac'


async def sharer(world: World, files: dict[str, bytes], **hooks: object) -> Client:
    """A client that shares ``files`` in the directory ``Music``"""
    music = world.root / 'Music'
    for name, data in files.items():
        path = music / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    shares = SharesConfig((SharedDirectoryConfig(music),), scan_on_start=False)
    client = StrictClient(replace(world.config('alice'), shares=shares), attribute_extractor=lambda path: None, **hooks)  # type: ignore[arg-type]
    world.clients.append(client)
    await client.start()
    await client.shares.scan()
    await eventually(lambda: client.shares.stats().files == len(files))
    return client


def uploads(client: Client) -> list[TransferSnapshot]:
    return [transfer.snapshot() for transfer in client.transfers.list() if transfer.direction is UP]


def limited(client: Client, limits: LimitsConfig) -> Config:
    return replace(client.config, network=replace(client.config.network, limits=limits))


async def test_a_file_goes_from_one_client_to_the_other(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    bob = await world.start('bob')
    events: list[object] = []
    alice.events.on(TransferAdded, events.append)
    alice.events.on(TransferStateChanged, events.append)

    transfer = await bob.transfers.download('alice', SONG)
    snapshot = await finished(transfer.wait())
    await eventually(lambda: uploads(alice)[0].state is S.COMPLETE)

    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(DATA),
        bytes_transferred=len(DATA),
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=world.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert digest((world.root / 'downloads' / 'song.flac').read_bytes()) == digest(DATA)
    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(DATA),
        bytes_transferred=len(DATA),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert snapshot.created_at <= snapshot.started_at <= snapshot.finished_at
    assert upload.created_at <= upload.started_at <= upload.finished_at
    await eventually(lambda: len(events) == 4)
    added, connecting, transferring, complete = events
    assert isinstance(added, TransferAdded)
    assert added.snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.QUEUED,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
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
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.CONNECTING,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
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
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.TRANSFERRING,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=None,
        connecting_step=AttemptStep.TRANSFERRING,
    )
    assert isinstance(complete, TransferStateChanged)
    assert complete.previous is TransferState.TRANSFERRING
    assert complete.snapshot == upload
    stats = alice.transfers.stats()
    assert (stats.upload_slots, stats.free_upload_slots, stats.queued_uploads) == (2, 2, 0)


async def test_the_progress_of_both_sides(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    await alice.update_config(limited(alice, LimitsConfig(upload_kbps=100)))
    bob = await world.start('bob')
    for client in (alice, bob):
        transfers = replace(client.config.transfers, progress_interval=0.05)
        await client.update_config(replace(client.config, transfers=transfers))

    sent: list[TransfersProgressed] = []
    received: list[TransfersProgressed] = []
    alice.events.on(TransfersProgressed, sent.append)
    bob.events.on(TransfersProgressed, received.append)

    transfer = await bob.transfers.download('alice', SONG)
    await eventually(lambda: len(sent) > 1 and len(received) > 1)

    [upload] = sent[1].updates
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.TRANSFERRING,
        size=len(DATA),
        bytes_transferred=IsInt(gt=0, lt=len(DATA)),
        speed=IsPositiveFloat,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=None,
        connecting_step=AttemptStep.TRANSFERRING,
    )
    [download] = received[1].updates
    assert download == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.TRANSFERRING,
        size=len(DATA),
        bytes_transferred=IsInt(gt=0, lt=len(DATA)),
        speed=IsPositiveFloat,
        destination=world.root / 'downloads' / 'song.flac',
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
    await alice.update_config(limited(alice, LimitsConfig()))
    await finished(transfer.wait())


async def test_more_files_than_a_user_can_have_waiting(world: World):
    alice = await sharer(world, {'1.flac': DATA, '2.flac': DATA})
    transfers = replace(alice.config.transfers, upload_slots=0, max_queued_files_per_user=1)
    await alice.update_config(replace(alice.config, transfers=transfers))
    bob = await world.start('bob')

    first = await bob.transfers.download('alice', 'Music\\1.flac')
    await eventually(lambda: uploads(alice))
    second = await bob.transfers.download('alice', 'Music\\2.flac')
    await eventually(lambda: second.snapshot().queue.remote_reason is not None)

    assert first.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path='Music\\1.flac',
        state=TransferState.QUEUED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / '1.flac',
        incomplete_path=None,
        local_path=None,
        queue=QueueInfo(QueueLocation.REMOTE, position=None, waiting_for=None, remote_reason=None),
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=None,
    )
    assert second.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path='Music\\2.flac',
        state=TransferState.QUEUED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / '2.flac',
        incomplete_path=None,
        local_path=None,
        queue=QueueInfo(
            QueueLocation.LOCAL,
            position=None,
            waiting_for=QueueWait.TEMPORARILY_REFUSED,
            remote_reason='Too many files',
        ),
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=None,
    )
    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path='Music\\1.flac',
        state=TransferState.QUEUED,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / '1.flac',
        queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=QueueWait.SLOT, remote_reason=None),
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=None,
    )

    await alice.update_config(replace(alice.config, transfers=replace(transfers, upload_slots=1)))
    for transfer, name in ((first, '1.flac'), (second, '2.flac')):
        snapshot = await finished(transfer.wait())
        assert snapshot == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=f'Music\\{name}',
            state=TransferState.COMPLETE,
            size=len(DATA),
            bytes_transferred=len(DATA),
            speed=0.0,
            destination=world.root / 'downloads' / name,
            incomplete_path=None,
            local_path=world.root / 'downloads' / name,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )


async def test_the_place_in_the_queue(world: World):
    alice = await sharer(world, {'1.flac': DATA, '2.flac': DATA})
    await alice.update_config(replace(alice.config, transfers=replace(alice.config.transfers, upload_slots=0)))
    bob = await world.start('bob')
    await bob.transfers.download('alice', 'Music\\1.flac')
    await eventually(lambda: len(uploads(alice)) == 1)
    transfer = await bob.transfers.download('alice', 'Music\\2.flac')
    await eventually(lambda: len(uploads(alice)) == 2)

    place = await finished(transfer.request_place_in_queue())

    assert place == 2
    assert transfer.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path='Music\\2.flac',
        state=TransferState.QUEUED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / '2.flac',
        incomplete_path=None,
        local_path=None,
        queue=QueueInfo(QueueLocation.REMOTE, position=2, waiting_for=None, remote_reason=None),
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=None,
    )


async def test_an_empty_file(world: World):
    alice = await sharer(world, {'song.flac': b''})
    bob = await world.start('bob')

    transfer = await bob.transfers.download('alice', SONG)
    snapshot = await finished(transfer.wait())
    await eventually(lambda: uploads(alice)[0].state is S.COMPLETE)

    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=0,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=world.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=0,
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert (world.root / 'downloads' / 'song.flac').read_bytes() == b''


async def test_many_files_arrive_one_after_the_other(world: World):
    files = {f'{number}.flac': bytes([number]) * (1000 + number) for number in range(12)}
    alice = await sharer(world, files)
    bob = await world.start('bob')
    busiest = 0

    def look(event: object) -> None:
        nonlocal busiest
        busiest = max(busiest, sum(u.state in (S.CONNECTING, S.TRANSFERRING) for u in uploads(alice)))

    alice.events.on(TransferStateChanged, look)

    transfers = [await bob.transfers.download('alice', f'Music\\{name}') for name in files]
    snapshots = [await finished(transfer.wait()) for transfer in transfers]
    await eventually(lambda: all(upload.state is S.COMPLETE for upload in uploads(alice)))

    assert snapshots == [
        TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path=f'Music\\{name}',
            state=TransferState.COMPLETE,
            size=len(data),
            bytes_transferred=len(data),
            speed=0.0,
            destination=world.root / 'downloads' / name,
            incomplete_path=None,
            local_path=world.root / 'downloads' / name,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        for name, data in files.items()
    ]
    # They can be asked for in another order
    assert sorted(uploads(alice), key=lambda upload: upload.size) == [
        TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.UPLOAD,
            username='bob',
            remote_path=f'Music\\{name}',
            state=TransferState.COMPLETE,
            size=len(data),
            bytes_transferred=len(data),
            speed=0.0,
            destination=None,
            incomplete_path=None,
            local_path=world.root / 'Music' / name,
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=IsNow(tz=UTC, delta=60),
            started_at=IsNow(tz=UTC, delta=60),
            finished_at=IsNow(tz=UTC, delta=60),
            connecting_step=None,
        )
        for name, data in files.items()
    ]
    for name, data in files.items():
        assert (world.root / 'downloads' / name).read_bytes() == data

    assert busiest == 1


async def test_a_user_who_cannot_be_reached_for_the_file(world: World, mock_server: tuple[MockServer, int]):
    # Bob asked over a connection that is still open, the one for the contents
    # of the file is made by alice
    alice = await sharer(world, {'song.flac': DATA})
    waiting = replace(
        alice.config.transfers,
        upload_slots=0,
        retry=RetryPolicy(initial_backoff=timedelta(hours=1), max_backoff=timedelta(hours=1)),
    )
    await alice.update_config(replace(alice.config, transfers=waiting))
    bob = await world.start('bob')
    transfer = await bob.transfers.download('alice', SONG)
    await eventually(lambda: uploads(alice))

    async with cannot_be_reached(mock_server[0], 'alice', 'bob'):
        await alice.update_config(replace(alice.config, transfers=replace(waiting, upload_slots=1)))
        await eventually(lambda: uploads(alice)[0].retry.attempts)

    in_an_hour = datetime.now(UTC) + timedelta(hours=1)
    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.QUEUED,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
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
    # Bob is not told, and waits for the connection until it takes too long
    assert transfer.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.CONNECTING,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=AttemptStep.AWAITING_CONNECTION,
    )


async def test_a_user_who_cannot_be_reached_for_the_file_too_often(world: World, mock_server: tuple[MockServer, int]):
    alice = await sharer(world, {'song.flac': DATA})
    waiting = replace(alice.config.transfers, upload_slots=0, retry=RetryPolicy(max_failures_without_progress=1))
    await alice.update_config(replace(alice.config, transfers=waiting))
    bob = await world.start('bob')
    transfer = await bob.transfers.download('alice', SONG)
    await eventually(lambda: uploads(alice))

    async with cannot_be_reached(mock_server[0], 'alice', 'bob'):
        await alice.update_config(replace(alice.config, transfers=replace(waiting, upload_slots=1)))
        await eventually(lambda: uploads(alice)[0].state is S.FAILED)

    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=1, next_attempt_at=None, last_failure=TransferFailure.CONNECTION_FAILED),
        failure=FailureInfo(
            TransferFailure.ATTEMPTS_EXHAUSTED,
            remote_reason=None,
            message='1 failures without progress, the last : connection_failed',
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert transfer.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.CONNECTING,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=AttemptStep.AWAITING_CONNECTION,
    )


async def test_a_file_that_is_not_shared(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    bob = await world.start('bob')

    path = 'Music\\..\\secret.txt'
    transfer = await bob.transfers.download('alice', path)
    snapshot = await finished(transfer.wait())

    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=path,
        state=TransferState.FAILED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'secret.txt',
        incomplete_path=None,
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.FILE_NOT_SHARED,
            remote_reason='File not shared.',
            message='the peer refused : File not shared.',
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert uploads(alice) == []


async def test_the_policy_refuses_with_a_standard_message(world: World):
    class NobodyToday:
        def allow(self, request: UploadRequest, user: object) -> Allow | Reject:
            return Reject(RejectReason.BANNED)

        def rank(self, upload: object, user: object) -> int:
            return 0

    alice = await sharer(world, {'song.flac': DATA}, upload_policy=NobodyToday())
    bob = await world.start('bob')

    snapshot = await finished((await bob.transfers.download('alice', SONG)).wait())

    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.REMOTE_REJECTED, remote_reason='Banned', message='the peer refused : Banned'
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert uploads(alice) == []


async def test_a_download_goes_on_where_it_stopped(world: World):
    data = DATA * 20
    alice = await sharer(world, {'song.flac': data})
    await alice.update_config(limited(alice, LimitsConfig(upload_kbps=2000)))
    bob = await world.start('bob')
    transfer = await bob.transfers.download('alice', SONG)
    await eventually(lambda: transfer.snapshot().bytes_transferred > 0)

    await transfer.pause()
    paused = transfer.snapshot()
    assert paused == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.PAUSED,
        size=len(data),
        bytes_transferred=IsInt(gt=0, lt=len(data)),
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=IsInstance(Path),
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=None,
        connecting_step=None,
    )
    assert paused.incomplete_path.parent == world.root / 'downloads' / '.incomplete'
    assert paused.incomplete_path.name.endswith('song.flac')
    await alice.update_config(limited(alice, LimitsConfig()))
    await transfer.resume()

    snapshot = await finished(transfer.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(data),
        bytes_transferred=len(data),
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=world.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert digest((world.root / 'downloads' / 'song.flac').read_bytes()) == digest(data)
    await eventually(lambda: uploads(alice)[0].state is S.COMPLETE)
    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(data),
        bytes_transferred=len(data),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )


async def test_an_upload_that_is_aborted_is_refused_and_the_file_stays(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    await alice.update_config(replace(alice.config, transfers=replace(alice.config.transfers, upload_slots=0)))
    bob = await world.start('bob')
    transfer = await bob.transfers.download('alice', SONG)
    await eventually(lambda: uploads(alice))
    [upload] = alice.transfers.list()
    assert upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.QUEUED,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=QueueWait.SLOT, remote_reason=None),
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=None,
    )
    assert await finished(transfer.request_place_in_queue()) == 1
    assert transfer.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.QUEUED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=None,
        queue=QueueInfo(QueueLocation.REMOTE, position=1, waiting_for=None, remote_reason=None),
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=None,
    )

    await upload.abort()

    assert upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.ABORTED,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    snapshot = await finished(transfer.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.REMOTE_REJECTED, remote_reason='Cancelled', message='the peer refused : Cancelled'
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert (world.root / 'Music' / 'song.flac').read_bytes() == DATA
    await upload.remove()
    assert (world.root / 'Music' / 'song.flac').read_bytes() == DATA


async def test_a_complete_file_can_be_asked_for_again(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    bob = await world.start('bob')
    first = await bob.transfers.download('alice', SONG)
    await finished(first.wait())
    await eventually(lambda: uploads(alice)[0].state is S.COMPLETE)
    await first.remove()
    (world.root / 'downloads' / 'song.flac').unlink()

    again = await bob.transfers.download('alice', SONG)

    snapshot = await finished(again.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(DATA),
        bytes_transferred=len(DATA),
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=world.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert (world.root / 'downloads' / 'song.flac').read_bytes() == DATA
    await eventually(lambda: uploads(alice)[0].state is S.COMPLETE)
    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(DATA),
        bytes_transferred=len(DATA),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )


async def test_a_user_who_is_blocked_is_refused(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    await alice.users.block('bob', BlockFlag.UPLOADS)
    bob = await world.start('bob')

    snapshot = await finished((await bob.transfers.download('alice', SONG)).wait())

    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.FILE_NOT_SHARED,
            remote_reason='File not shared.',
            message='the peer refused : File not shared.',
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert uploads(alice) == []


async def test_a_user_who_is_blocked_while_waiting_is_told(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    await alice.update_config(replace(alice.config, transfers=replace(alice.config.transfers, upload_slots=0)))
    bob = await world.start('bob')
    transfer = await bob.transfers.download('alice', SONG)
    await eventually(lambda: uploads(alice))

    await alice.users.block('bob')

    snapshot = await finished(transfer.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.FILE_NOT_SHARED,
            remote_reason='File not shared.',
            message='the peer refused : File not shared.',
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(TransferFailure.BLOCKED, remote_reason=None, message='the user is blocked'),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )


async def test_what_a_link_leads_to_is_excluded_while_it_is_sent(world: World):
    """The path of the file stays allowed, only the disk tells where it is"""
    outside = world.root / 'outside'
    outside.mkdir()
    (outside / 'song.flac').write_bytes(DATA)
    (world.root / 'Music').mkdir()
    try:
        (world.root / 'Music' / 'link').symlink_to(outside, target_is_directory=True)

    except OSError as exc:
        if sys.platform != 'win32':
            raise

        pytest.skip(f"no links here : {exc}")

    alice = await sharer(world, {'link/song.flac': DATA})
    await alice.update_config(limited(alice, LimitsConfig(upload_kbps=32)))
    bob = await world.start('bob')
    path = 'Music\\link\\song.flac'
    transfer = await bob.transfers.download('alice', path)
    await eventually(lambda: uploads(alice) and uploads(alice)[0].bytes_transferred > 0)

    rules = replace(alice.config.shares.exclude, paths=(outside,))
    await alice.update_config(replace(alice.config, shares=replace(alice.config.shares, exclude=rules)))

    await eventually(lambda: uploads(alice)[0].state is S.FAILED)
    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=path,
        state=TransferState.FAILED,
        size=len(DATA),
        bytes_transferred=IsInt(gt=0, lt=len(DATA)),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'link' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(TransferFailure.FILE_NOT_SHARED, remote_reason=None, message='refused : File not shared.'),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    snapshot = await finished(transfer.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=path,
        state=TransferState.FAILED,
        size=len(DATA),
        bytes_transferred=IsInt(gt=0, lt=len(DATA)),
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=IsInstance(Path),
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.FILE_NOT_SHARED,
            remote_reason='File not shared.',
            message='the peer refused : File not shared.',
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert snapshot.incomplete_path.parent == world.root / 'downloads' / '.incomplete'
    assert snapshot.incomplete_path.name.endswith('song.flac')


async def test_an_older_client_asks_with_a_ticket(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    bob = await world.start('bob')
    await alice.update_config(replace(alice.config, transfers=replace(alice.config.transfers, upload_slots=0)))
    run = bob._run
    for path, reason in ((SONG, 'Queued'), ('Music\\other', 'File not shared.')):
        async with run.requests.expect(m.PeerTransferReply.Request, peer='alice', key=77) as expected:
            await run.pool.send('alice', m.PeerTransferRequest.Request(0, 77, path))
            reply = await finished(expected.wait(10))

        assert (reply.allowed, reply.reason) == (False, reason)

    await eventually(lambda: len(uploads(alice)) == 1)
    [upload] = uploads(alice)
    assert upload == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.QUEUED,
        size=len(DATA),
        bytes_transferred=0,
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=world.root / 'Music' / 'song.flac',
        queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=QueueWait.SLOT, remote_reason=None),
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=None,
    )
