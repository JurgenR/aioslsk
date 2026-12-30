"""``client.transfers`` and the handles, against the transfers of the core"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from aioslsk._api.handles import Transfer
from aioslsk._api.remote_shares import RemoteShares
from aioslsk._api.run import RunAccess
from aioslsk._api.transfers import DirectoryDownloadError
from aioslsk._api.transfers import Transfers as TransfersApi
from aioslsk._api.users import BROWSE_TIMEOUT
from aioslsk._core.transfers.component import Transfers
from aioslsk._model.config import DownloadConfig, TransferConfig
from aioslsk._model.enums import RemoteSharesStatus, TransferDirection, TransferFailure, TransferState
from aioslsk._model.errors import (
    AioSlskError,
    ClientStoppedError,
    InvalidTransferOperation,
    PeerError,
    StoreError,
    TransferAbortedError,
    TransferFailedError,
    TransferRemovedError,
    UnsafeDownloadPathError,
)
from aioslsk._model.shares import AudioAttributes, DirectoryListing, RemoteFile, SharesListing
from aioslsk._model.transfers import FailureInfo
from aioslsk._transport.requests import RequestRegistry
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import FakeUsers, MemoryStore, make_ports
from tests.unit.core.transfers.test_component import INSTALL, FakePeers
from tests.waiting import let_the_loop_run

S = TransferState
FILE = '@@m\\Artist\\track.flac'


class Rig:
    def __init__(self, root: Path, clock: ManualClock, scope: TaskScope) -> None:
        from aioslsk._core.storage.filesystem import FileSystemDownloadStorage

        config = TransferConfig(download=DownloadConfig(directory=root / 'downloads', min_free_space=0))
        self.storage = FileSystemDownloadStorage(ConfigView.fixed(config.download), INSTALL, platform='linux')
        self.transfers = Transfers(
            MemoryStore(),  # type: ignore[arg-type]
            lambda event: None,
            clock,
            scope,
            ConfigView.fixed(config),
            FakeUsers(),
            FakePeers(),
            RequestRegistry(strict=True),
            make_ports(),
            self.storage,
        )
        self.root = root
        self.user_service = Lister()
        self.running = True
        self.store_id = 'store-1'
        self.api = TransfersApi(RunAccess(lambda: self, lambda: self.running))

    @property
    def opened_transfers(self) -> tuple[Transfers, str]:
        return self.transfers, self.store_id


@pytest_asyncio.fixture
async def rig(tmp_path: Path, clock: ManualClock, scope: TaskScope) -> AsyncIterator[Rig]:
    rig = Rig(tmp_path, clock, scope)
    yield rig
    await rig.transfers.stop()
    await rig.storage.close()


class Lister:
    """The user that is asked what is in a directory"""

    def __init__(self, *directories: DirectoryListing) -> None:
        self.directories = directories
        self.asked: list[tuple[object, ...]] = []
        self.error: Exception | None = None

    async def browse(self, *args: object) -> SharesListing:
        self.asked.append(args)
        if self.error is not None:
            raise self.error

        return SharesListing('alice', self.directories, (listing('Music\\Album\\locked', 'x'),))

    async def get_directory(self, *args: object) -> DirectoryListing:
        self.asked.append(args)
        return self.directories[0]


def listing(directory: str, *names: str) -> DirectoryListing:
    files = (RemoteFile(f'{directory}\\{name}', 1, '', AudioAttributes()) for name in names)
    return DirectoryListing(directory, tuple(files))


class OpenedList:
    """A list of shares that is on disk"""

    def __init__(self, *directories: DirectoryListing) -> None:
        self.directories = directories
        self.username = 'alice'
        self.status = RemoteSharesStatus.COMPLETE
        self.closed = True
        """So that nobody is warned about it"""
        self.asked: list[tuple[str, bool]] = []
        self.error: Exception | None = None

    async def read_directory(self, directory: str, recursive: bool, add) -> None:
        self.asked.append((directory, recursive))
        for listing in self.directories:
            add([listing])

        if self.error is not None:
            raise self.error


class TestDownloadDirectory:
    ALBUM = 'Music\\Album'

    @pytest.fixture(autouse=True)
    def album(self, rig: Rig) -> None:
        rig.user_service = Lister(listing(self.ALBUM, 'b', 'a'), listing(self.ALBUM + '\\CD1', 'c'))

    async def test_everything_below_it(self, rig: Rig):
        found = await rig.api.download_directory('alice', self.ALBUM + '\\')

        assert rig.user_service.asked == [('alice', BROWSE_TIMEOUT, self.ALBUM + '\\')]
        assert [transfer.remote_path for transfer in found] == [
            'Music\\Album\\b',
            'Music\\Album\\a',
            'Music\\Album\\CD1\\c',
        ]
        assert found == rig.api.list()
        assert found[2].snapshot().destination == rig.root / 'downloads' / 'Album' / 'CD1' / 'c'

    async def test_only_the_directory_itself(self, rig: Rig, tmp_path: Path):
        found = await rig.api.download_directory('alice', self.ALBUM, recursive=False, directory=tmp_path / 'x')

        assert rig.user_service.asked == [('alice', self.ALBUM)]
        assert [transfer.snapshot().destination for transfer in found] == [
            tmp_path / 'x' / 'Album' / 'b',
            tmp_path / 'x' / 'Album' / 'a',
        ]

    async def test_a_directory_that_is_sent_twice(self, rig: Rig):
        rig.user_service = Lister(*[listing(self.ALBUM, 'a')] * 2)
        assert len(await rig.api.download_directory('alice', self.ALBUM)) == 1

    @pytest.mark.parametrize('recursive', [True, False])
    async def test_a_name_that_is_not_one_name_is_left_out(
        self, rig: Rig, recursive: bool, caplog: pytest.LogCaptureFixture
    ):
        """It would be put in another folder, or in the place of the folder"""
        rig.user_service = Lister(listing(self.ALBUM, 'CD1\\x', '', 'a', '..', '.', 'b\\', '\\c', 'd..'))

        found = await rig.api.download_directory('alice', self.ALBUM, recursive=recursive)

        album = rig.root / 'downloads' / 'Album'
        assert [transfer.remote_path for transfer in found] == ['Music\\Album\\a', 'Music\\Album\\d..']
        assert [transfer.snapshot().destination for transfer in found] == [album / 'a', album / 'd__']
        assert 'skipped 6 files from alice' in caplog.text

    async def test_folders_that_get_the_same_name(self, rig: Rig):
        rig.user_service = Lister(
            listing(self.ALBUM + '\\Disc:1', 'a', 'b'), listing(self.ALBUM + '\\Disc?1', 'a', 'b')
        )

        found = await rig.api.download_directory('alice', self.ALBUM)

        album = rig.root / 'downloads' / 'Album'
        places = [album / folder / name for folder in ('Disc_1', 'Disc_1 (1)') for name in 'ab']
        assert [transfer.snapshot().destination for transfer in found] == places
        assert await rig.api.download_directory('alice', self.ALBUM) == found

    async def test_a_directory_that_is_not_shared(self, rig: Rig):
        rig.user_service = Lister()
        assert await rig.api.download_directory('alice', self.ALBUM) == []

    async def test_from_a_list_that_is_there(self, rig: Rig, caplog: pytest.LogCaptureFixture):
        first, second = listing(self.ALBUM, 'b', 'x\\y'), listing(self.ALBUM + '\\CD1', 'c')
        opened = OpenedList(first, second, listing(self.ALBUM, 'b'))
        shares = RemoteShares(opened)  # type: ignore[arg-type]

        found = await rig.api.download_directory('alice', self.ALBUM, shares=shares)

        assert [transfer.remote_path for transfer in found] == ['Music\\Album\\b', 'Music\\Album\\CD1\\c']
        assert found[1].snapshot().destination == rig.root / 'downloads' / 'Album' / 'CD1' / 'c'
        assert 'skipped 1 files from alice' in caplog.text
        assert await rig.api.download_directory('alice', self.ALBUM, shares=shares, recursive=False) == found
        assert opened.asked == [(self.ALBUM, True), (self.ALBUM, False)]
        assert rig.user_service.asked == []

    @pytest.mark.parametrize('status', [status for status in RemoteSharesStatus if status != 'complete'])
    async def test_a_list_that_is_not_complete(self, rig: Rig, status: RemoteSharesStatus):
        opened = OpenedList(listing(self.ALBUM, 'b'))
        opened.status = status
        with pytest.raises(ValueError, match=f'not complete, it is {status.value}'):
            await rig.api.download_directory('alice', self.ALBUM, shares=RemoteShares(opened))  # type: ignore[arg-type]

        assert opened.asked == []

    async def test_a_list_of_another_user(self, rig: Rig):
        opened = OpenedList(listing(self.ALBUM, 'b'))
        with pytest.raises(ValueError, match='of alice, not of bob'):
            await rig.api.download_directory('bob', self.ALBUM, shares=RemoteShares(opened))  # type: ignore[arg-type]

        assert opened.asked == []

    async def test_a_list_that_ends_half_way(self, rig: Rig):
        opened = OpenedList(listing(self.ALBUM, 'b'))
        opened.error = AioSlskError('closed')
        with pytest.raises(AioSlskError, match='closed') as caught:
            await rig.api.download_directory('alice', self.ALBUM, shares=RemoteShares(opened))  # type: ignore[arg-type]

        assert not isinstance(caught.value, DirectoryDownloadError)
        assert rig.api.list() == []

    async def test_how_long_the_user_may_take(self, rig: Rig):
        await rig.api.download_directory('alice', self.ALBUM, timeout=900)
        assert rig.user_service.asked == [('alice', 900, self.ALBUM)]

        for timeout in (0, -1, float('nan')):
            with pytest.raises(ValueError, match='timeout'):
                await rig.api.download_directory('alice', self.ALBUM, timeout=timeout)

        assert len(rig.user_service.asked) == 1

    async def test_what_is_wrong_is_said_before_the_user_is_asked(self, rig: Rig):
        for name in ('', '\\'):
            with pytest.raises(ValueError, match='remote_directory'):
                await rig.api.download_directory('alice', name)

        with pytest.raises(UnsafeDownloadPathError):
            await rig.api.download_directory('alice', self.ALBUM, directory='..')

        rig.running = False
        with pytest.raises(ClientStoppedError):
            await rig.api.download_directory('alice', self.ALBUM)

        assert rig.user_service.asked == []

    async def test_a_user_that_cannot_be_reached(self, rig: Rig):
        rig.user_service.error = PeerError('gone')
        with pytest.raises(PeerError, match='gone'):
            await rig.api.download_directory('alice', self.ALBUM)

        assert rig.api.list() == []

    async def test_a_failure_tells_what_is_queued(self, rig: Rig, monkeypatch: pytest.MonkeyPatch):
        insert = MemoryStore.insert

        async def failing(store: MemoryStore, transfer):
            if transfer.remote_path.endswith('\\a'):
                raise StoreError('disk full')

            return await insert(store, transfer)

        monkeypatch.setattr(MemoryStore, 'insert', failing)

        with pytest.raises(DirectoryDownloadError, match='2 of them') as caught:
            await rig.api.download_directory('alice', self.ALBUM)

        assert isinstance(caught.value.__cause__, StoreError)
        assert [transfer.remote_path for transfer in caught.value.queued] == [
            'Music\\Album\\b',
            'Music\\Album\\CD1\\c',
        ]
        assert list(caught.value.queued) == rig.api.list()

    async def test_a_cancellation_tells_it_too(self, rig: Rig, scope: TaskScope, monkeypatch: pytest.MonkeyPatch):
        insert = MemoryStore.insert
        reached, release = asyncio.Event(), asyncio.Event()

        async def waiting(store: MemoryStore, transfer):
            reached.set()
            await release.wait()
            return await insert(store, transfer)

        monkeypatch.setattr(MemoryStore, 'insert', waiting)
        found: list[object] = []

        async def run() -> None:
            try:
                await rig.api.download_directory('alice', self.ALBUM)

            except asyncio.CancelledError as exc:
                found.extend(exc.queued)  # type: ignore[attr-defined]
                raise

        task = scope.spawn(run(), name='folder')
        await reached.wait()
        task.cancel()
        await let_the_loop_run()
        release.set()
        await asyncio.wait([task])

        assert task.cancelled()
        assert len(found) == 3 and found == rig.api.list()

    async def test_a_cancellation_while_the_user_is_asked(self, rig: Rig, scope: TaskScope):
        asked = asyncio.Event()

        async def browse(*args: object) -> SharesListing:
            asked.set()
            await asyncio.Event().wait()
            raise AssertionError

        rig.user_service.browse = browse  # type: ignore[method-assign]
        task = scope.spawn(rig.api.download_directory('alice', self.ALBUM), name='folder')
        await asked.wait()
        task.cancel()
        await asyncio.wait([task])

        assert task.cancelled() and rig.api.list() == []


class TestHandle:
    async def test_it_knows_what_it_is_for(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)

        assert (transfer.direction, transfer.username, transfer.remote_path) == (
            TransferDirection.DOWNLOAD,
            'alice',
            FILE,
        )
        assert transfer.state is S.QUEUED
        assert transfer.snapshot().id == transfer.id

    async def test_handles_of_one_transfer_are_equal_and_hash_alike(self, rig: Rig):
        first = await rig.api.download('alice', FILE)
        other = await rig.api.download('alice', 'other')

        again = rig.api.get(first.id)

        assert again == first and hash(again) == hash(first)
        assert first != other
        assert len({first, again, other}) == 2
        assert first != 'transfer'

    async def test_the_same_id_in_another_database_is_another_transfer(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        rig.store_id = 'store-2'

        with pytest.raises(TransferRemovedError):
            transfer.snapshot()
        with pytest.raises(TransferRemovedError):
            await transfer.pause()

    async def test_a_removed_transfer_raises_on_every_use(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)

        await transfer.remove()

        for use in (
            transfer.pause,
            transfer.resume,
            transfer.restart,
            transfer.set_destination,
            transfer.abort,
            transfer.wait,
            transfer.request_place_in_queue,
        ):
            with pytest.raises(TransferRemovedError):
                await use()
        with pytest.raises(TransferRemovedError):
            _ = transfer.state
        await transfer.remove()  # removing what is gone is fine
        assert (transfer.username, transfer.remote_path) == ('alice', FILE)  # what it was for stays

    async def test_a_stopped_client_refuses_but_the_handle_reads(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        rig.running = False

        assert transfer.state is S.QUEUED
        for use in (transfer.pause, transfer.resume, transfer.abort, transfer.remove, transfer.wait):
            with pytest.raises(ClientStoppedError):
                await use()

    async def test_the_wrong_state_is_an_invalid_operation(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        await transfer.abort()

        with pytest.raises(InvalidTransferOperation) as caught:
            await transfer.resume()
        with pytest.raises(InvalidTransferOperation):
            await transfer.pause()

        assert caught.value.transfer_id == transfer.id

    async def test_a_restart_and_a_destination(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        with pytest.raises(InvalidTransferOperation):
            await transfer.restart()
        await transfer.abort()

        await transfer.restart()
        await transfer.set_destination(directory='albums', filename='x.flac')

        assert transfer.state is S.QUEUED
        destination = transfer.snapshot().destination
        assert destination is not None and destination.parts[-2:] == ('albums', 'x.flac')

    async def test_an_upload_does_neither(self, rig: Rig):
        record = await rig.transfers.service.begin_upload('alice', FILE, Path('/shared/track.flac'), 10)
        upload = rig.api.get(record.id)
        assert upload is not None

        with pytest.raises(InvalidTransferOperation, match='only a download'):
            await upload.restart()
        with pytest.raises(InvalidTransferOperation, match='only a download'):
            await upload.set_destination(directory='albums')

    async def test_the_place_in_queue_needs_a_download_that_waits(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE, paused=True)

        with pytest.raises(InvalidTransferOperation):
            await transfer.request_place_in_queue()

    async def test_wait_returns_the_snapshot_it_ended_with(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        await transfer.abort()

        snapshot = await transfer.wait()

        assert snapshot.state is S.ABORTED

    async def test_wait_can_raise_for_a_failure(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        record = rig.transfers.service.get(transfer.id)
        assert record is not None
        rig.transfers.service.move(record, S.FAILED, FailureInfo(TransferFailure.FILE_NOT_SHARED, 'nope', 'refused'))

        assert (await transfer.wait()).state is S.FAILED
        with pytest.raises(TransferFailedError) as caught:
            await transfer.wait(raise_on_failure=True)

        assert caught.value.failure.remote_reason == 'nope'
        assert 'refused' in str(caught.value)

    async def test_wait_does_not_raise_for_an_abort_when_asked_to_raise_on_failure(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        await transfer.abort()

        assert (await transfer.wait(raise_on_failure=True)).state is S.ABORTED


class TestApi:
    async def test_download_gives_a_handle_for_a_download_that_exists(self, rig: Rig):
        first = await rig.api.download('alice', FILE)

        assert await rig.api.download('alice', FILE) == first

    async def test_get_and_find(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)

        assert rig.api.get(transfer.id) == transfer
        assert rig.api.get(999) is None
        assert rig.api.find('alice', FILE, TransferDirection.DOWNLOAD) == transfer
        assert rig.api.find('alice', FILE, TransferDirection.UPLOAD) is None

    async def test_list_filters(self, rig: Rig):
        a = await rig.api.download('alice', 'a')
        b = await rig.api.download('bob', 'b', paused=True)

        assert rig.api.list() == [a, b]
        assert rig.api.list(username='bob') == [b]
        assert rig.api.list(states={S.PAUSED}) == [b]
        assert rig.api.list(direction=TransferDirection.UPLOAD) == []

    async def test_clear_removes_what_is_in_the_states(self, rig: Rig):
        a = await rig.api.download('alice', 'a')
        b = await rig.api.download('bob', 'b')
        await a.abort()

        await rig.api.clear({S.ABORTED})

        assert rig.api.list() == [b]

    async def test_clear_defaults_to_the_completed(self, rig: Rig):
        a = await rig.api.download('alice', 'a')
        await a.abort()

        await rig.api.clear()

        assert rig.api.list() == [a]

    async def test_a_stopped_client_refuses(self, rig: Rig):
        rig.running = False

        with pytest.raises(ClientStoppedError):
            await rig.api.download('alice', FILE)
        for call in (lambda: rig.api.get(1), lambda: rig.api.find('a', 'b', TransferDirection.DOWNLOAD), rig.api.list):
            with pytest.raises(ClientStoppedError):
                call()

    async def test_before_the_first_start(self):
        api = TransfersApi(RunAccess(lambda: SimpleNamespace(opened_transfers=None), lambda: True))

        with pytest.raises(ClientStoppedError):
            await api.download('alice', FILE)


class TestReading:
    async def receive(self, rig: Rig, transfer: Transfer, data: bytes) -> None:
        """All of the file, and the download is paused before it is finished"""
        service = rig.transfers.service
        record = service.get(transfer.id)
        assert record is not None
        rig.transfers.runtime.workflow(record).move(record, S.CONNECTING)
        service.set_size(record, len(data))
        writer = await rig.storage.open_partial(service.snapshot(record), len(data), resume=False)
        await writer.write(data)
        await writer.close()
        service.set_partial(record, writer.incomplete_path, len(data), len(data))
        rig.transfers.runtime.workflow(record).move(record, S.TRANSFERRING)
        rig.transfers.runtime.workflow(record).move(record, S.PAUSED)

    async def test_a_reader(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        await self.receive(rig, transfer, b'hello world')

        async with transfer.open_reader() as reader:
            assert await reader.wait_size() == reader.size == reader.available == 11
            assert await reader.read(5) == b'hello'
            reader.seek(6)
            assert (await reader.read(), await reader.read()) == (b'world', b'')

        with pytest.raises(ValueError, match='closed'):
            await reader.read()

    @pytest.mark.parametrize(
        ('start', 'end', 'expected'),
        [
            (0, None, [b'hell', b'o wo', b'rld']),
            (6, None, [b'worl', b'd']),
            (0, 5, [b'hell', b'o']),
            (4, 8, [b'o wo']),
            (6, 100, [b'worl', b'd']),
            (11, None, []),
            (50, 60, []),
            (5, 5, []),
            (5, 2, []),
        ],
    )
    async def test_a_part(self, rig: Rig, start: int, end: int | None, expected: list[bytes]):
        transfer = await rig.api.download('alice', FILE)
        await self.receive(rig, transfer, b'hello world')

        assert [chunk async for chunk in transfer.iter_bytes(start, end, chunk_size=4)] == expected

    @pytest.mark.parametrize('arguments', [{'start': -1}, {'end': -1}, {'chunk_size': 0}])
    async def test_a_mistake_is_told_at_once(self, rig: Rig, arguments: dict[str, int]):
        transfer = await rig.api.download('alice', FILE)

        with pytest.raises(ValueError):
            transfer.iter_bytes(**arguments)

    async def test_what_cannot_be_read(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        await transfer.abort()
        with pytest.raises(TransferAbortedError):
            transfer.iter_bytes()

        await transfer.remove()
        with pytest.raises(TransferRemovedError):
            transfer.open_reader()

        other = await rig.api.download('alice', FILE + '2')
        await rig.transfers.stop()
        rig.running = False
        with pytest.raises(ClientStoppedError):
            other.open_reader()

    async def test_an_upload_is_not_read(self, rig: Rig):
        record = await rig.transfers.service.begin_upload('alice', FILE, rig.root / 'x', 1)
        upload = rig.api.get(record.id)
        assert upload is not None

        with pytest.raises(InvalidTransferOperation, match='upload'):
            upload.open_reader()
