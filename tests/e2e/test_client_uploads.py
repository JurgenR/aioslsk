"""Files that go from one real client to another"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
import sys

import pytest

from aioslsk import (
    BlockFlag,
    Client,
    Config,
    FailureInfo,
    QueueInfo,
    QueueLocation,
    QueueWait,
    TransferDirection,
    TransferFailure,
    TransferSnapshot,
    TransferState,
)
from aioslsk.config import LimitsConfig, SharedDirectoryConfig, SharesConfig, UsersConfig
from aioslsk.events import TransferAdded, TransferStateChanged
from aioslsk.hooks import Allow, Reject, RejectReason, UploadRequest
from aioslsk.protocol import messages as m
from tests.e2e.test_client_downloads import (  # ruff: ignore[unused-import]
    DATA,
    StrictClient,
    World,
    digest,
    finished,
    mock_server,
    world,
)
from tests.snapshots import a_download, a_part_of, an_upload, times_are_in_order
from tests.waiting import eventually, let_the_loop_run

S = TransferState
UP = TransferDirection.UPLOAD
SONG = 'Music\\song.flac'
NOT_SHARED = FailureInfo(TransferFailure.FILE_NOT_SHARED, 'File not shared.', 'the peer refused : File not shared.')
WAITS_FOR_SLOT = QueueInfo(QueueLocation.LOCAL, waiting_for=QueueWait.SLOT)
CANCELLED = FailureInfo(TransferFailure.REMOTE_REJECTED, 'Cancelled', 'the peer refused : Cancelled')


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


def downloaded(world: World, name: str = 'song.flac') -> Path:
    return world.root / 'downloads' / name


def shared(world: World, name: str = 'song.flac') -> Path:
    return world.root / 'Music' / name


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

    assert snapshot == a_download(S.COMPLETE, SONG, destination=downloaded(world), size=len(DATA))
    assert digest(downloaded(world).read_bytes()) == digest(DATA)
    [upload] = uploads(alice)
    assert upload == an_upload(S.COMPLETE, SONG, local_path=shared(world), size=len(DATA))
    assert times_are_in_order(snapshot)
    assert times_are_in_order(upload)
    await eventually(lambda: events[-1].snapshot.state is S.COMPLETE)
    assert isinstance(events[0], TransferAdded)
    assert [e.snapshot.state for e in events[1:]] == [S.CONNECTING, S.TRANSFERRING, S.COMPLETE]
    stats = alice.transfers.stats()
    assert (stats.upload_slots, stats.free_upload_slots, stats.queued_uploads) == (2, 2, 0)


async def test_an_empty_file(world: World):
    alice = await sharer(world, {'song.flac': b''})
    bob = await world.start('bob')

    transfer = await bob.transfers.download('alice', SONG)
    snapshot = await finished(transfer.wait())
    await eventually(lambda: uploads(alice)[0].state is S.COMPLETE)

    assert snapshot == a_download(S.COMPLETE, SONG, destination=downloaded(world), size=0)
    [upload] = uploads(alice)
    assert upload == an_upload(S.COMPLETE, SONG, local_path=shared(world), size=0)
    assert downloaded(world).read_bytes() == b''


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
        a_download(S.COMPLETE, f'Music\\{name}', destination=downloaded(world, name), size=len(data))
        for name, data in files.items()
    ]
    assert uploads(alice) == [
        an_upload(S.COMPLETE, f'Music\\{name}', local_path=shared(world, name), size=len(data))
        for name, data in files.items()
    ]
    for name, data in files.items():
        assert downloaded(world, name).read_bytes() == data

    assert busiest == 1


async def test_a_file_that_is_not_shared(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    bob = await world.start('bob')

    path = 'Music\\..\\secret.txt'
    transfer = await bob.transfers.download('alice', path)
    snapshot = await finished(transfer.wait())

    assert snapshot == a_download(S.FAILED, path, destination=downloaded(world, 'secret.txt'), failure=NOT_SHARED)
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

    failure = FailureInfo(TransferFailure.REMOTE_REJECTED, 'Banned', 'the peer refused : Banned')
    assert snapshot == a_download(S.FAILED, SONG, destination=downloaded(world), failure=failure)
    assert uploads(alice) == []


async def test_a_download_goes_on_where_it_stopped(world: World):
    data = DATA * 20
    alice = await sharer(world, {'song.flac': data})
    await alice.update_config(limited(alice, LimitsConfig(upload_kbps=2000)))
    bob = await world.start('bob')
    transfer = await bob.transfers.download('alice', SONG)
    await eventually(lambda: transfer.snapshot().bytes_transferred > 0)

    await transfer.pause()
    assert transfer.snapshot() == a_download(S.PAUSED, SONG, destination=downloaded(world), size=len(data))
    await alice.update_config(limited(alice, LimitsConfig()))
    await transfer.resume()

    snapshot = await finished(transfer.wait())
    assert snapshot == a_download(S.COMPLETE, SONG, destination=downloaded(world), size=len(data))
    assert digest(downloaded(world).read_bytes()) == digest(data)
    await eventually(lambda: uploads(alice)[0].state is S.COMPLETE)
    [upload] = uploads(alice)
    assert upload == an_upload(S.COMPLETE, SONG, local_path=shared(world), size=len(data))


async def test_an_upload_that_is_aborted_is_refused_and_the_file_stays(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    await alice.update_config(replace(alice.config, transfers=replace(alice.config.transfers, upload_slots=0)))
    bob = await world.start('bob')
    transfer = await bob.transfers.download('alice', SONG)
    await eventually(lambda: uploads(alice))
    [upload] = alice.transfers.list()
    assert upload.snapshot() == an_upload(
        S.QUEUED, SONG, local_path=shared(world), size=len(DATA), queue=WAITS_FOR_SLOT
    )
    assert await finished(transfer.request_place_in_queue()) == 1
    assert transfer.snapshot() == a_download(
        S.QUEUED, SONG, destination=downloaded(world), queue=QueueInfo(QueueLocation.REMOTE, position=1)
    )

    await upload.abort()

    assert upload.snapshot() == an_upload(S.ABORTED, SONG, local_path=shared(world), size=len(DATA))
    snapshot = await finished(transfer.wait())
    assert snapshot == a_download(S.FAILED, SONG, destination=downloaded(world), failure=CANCELLED)
    assert shared(world).read_bytes() == DATA
    await upload.remove()
    assert shared(world).read_bytes() == DATA


async def test_a_complete_file_can_be_asked_for_again(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    bob = await world.start('bob')
    first = await bob.transfers.download('alice', SONG)
    await finished(first.wait())
    await eventually(lambda: uploads(alice)[0].state is S.COMPLETE)
    await first.remove()
    downloaded(world).unlink()

    again = await bob.transfers.download('alice', SONG)

    snapshot = await finished(again.wait())
    assert snapshot == a_download(S.COMPLETE, SONG, destination=downloaded(world), size=len(DATA))
    assert downloaded(world).read_bytes() == DATA
    await eventually(lambda: uploads(alice)[0].state is S.COMPLETE)
    [upload] = uploads(alice)
    assert upload == an_upload(S.COMPLETE, SONG, local_path=shared(world), size=len(DATA))


async def test_a_user_who_is_blocked_is_refused(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    await alice.users.block('bob', BlockFlag.UPLOADS)
    bob = await world.start('bob')

    snapshot = await finished((await bob.transfers.download('alice', SONG)).wait())

    assert snapshot == a_download(S.FAILED, SONG, destination=downloaded(world), failure=NOT_SHARED)
    assert uploads(alice) == []


async def test_a_user_who_is_blocked_while_waiting_is_told(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    await alice.update_config(replace(alice.config, transfers=replace(alice.config.transfers, upload_slots=0)))
    bob = await world.start('bob')
    transfer = await bob.transfers.download('alice', SONG)
    await eventually(lambda: uploads(alice))

    await alice.users.block('bob')

    snapshot = await finished(transfer.wait())
    assert snapshot == a_download(S.FAILED, SONG, destination=downloaded(world), failure=NOT_SHARED)
    failure = FailureInfo(TransferFailure.BLOCKED, message='refused : File not shared.')
    [upload] = uploads(alice)
    assert upload == an_upload(S.FAILED, SONG, local_path=shared(world), size=len(DATA), failure=failure)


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
    part = a_part_of(len(DATA))
    [upload] = uploads(alice)
    assert upload == an_upload(
        S.FAILED,
        path,
        local_path=shared(world, 'link/song.flac'),
        size=len(DATA),
        bytes_transferred=part,
        failure=FailureInfo(TransferFailure.FILE_NOT_SHARED, message='refused : File not shared.'),
    )
    snapshot = await finished(transfer.wait())
    assert snapshot == a_download(
        S.FAILED,
        path,
        destination=downloaded(world),
        size=len(DATA),
        bytes_transferred=part,
        failure=NOT_SHARED,
    )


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
    assert upload == an_upload(S.QUEUED, SONG, local_path=shared(world), size=len(DATA), queue=WAITS_FOR_SLOT)
