"""A download from the peer's side of a socket to the finished file"""

import asyncio
import errno
import hashlib
from pathlib import Path
import struct
import sys

import pytest
import pytest_asyncio

from aioslsk._core.transfers.attempts import AttemptOutcome, AttemptRegistry, OutcomeKind
from aioslsk._core.transfers.destination import DestinationPlanner
from aioslsk._core.transfers.finisher import StorageFinisher
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._core.transfers.service import TransferService
from aioslsk._core.transfers.storage import FileSystemDownloadStorage
from aioslsk._model.config import DownloadConfig, LimitsConfig
from aioslsk._model.enums import AttemptStep, TransferFailure, TransferState
from aioslsk._transport.connection import FileConnection
from aioslsk._transport.connector import IncomingPeer
from aioslsk._transport.limits import RateLimits
from aioslsk._transport.types import PeerKind
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import FakePeerConnection, FaultyOps, MemoryStore
from tests.unit.transport.helpers import Streams, socket_pair
from tests.waiting import eventually

S = TransferState
FILE = '@@m\\Artist\\Album\\track.flac'
TICKET = 5
INSTALL = 'abc123'
DATA = bytes((i * 7 + i // 256) % 256 for i in range(5000))


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Uploader:
    def __init__(self, streams: Streams) -> None:
        self.streams = streams

    async def start(self) -> int | None:
        """The offset that was asked for, ``None`` when we hung up instead"""
        self.streams.writer.write(struct.pack('<I', TICKET))
        await self.streams.writer.drain()
        try:
            return int(struct.unpack('<Q', await self.streams.reader.readexactly(8))[0])

        except asyncio.IncompleteReadError:
            return None

    async def send(self, data: bytes) -> None:
        self.streams.writer.write(data)
        await self.streams.writer.drain()

    def drop(self) -> None:
        self.streams.writer.close()


class World:
    def __init__(self, root: Path, clock: ManualClock, scope: TaskScope) -> None:
        self.root = root
        self.clock = clock
        self.store = MemoryStore()
        self.config = DownloadConfig(directory=root / 'downloads', min_free_space=0)
        view = ConfigView(lambda: self.config)
        self.service = TransferService(self.store, lambda event: None, clock, scope, strict=True)  # type: ignore[arg-type]
        self.ops = FaultyOps()
        self.storage = FileSystemDownloadStorage(view, INSTALL, ops=self.ops, platform='linux')
        self.finisher = StorageFinisher(self.service, self.storage, DestinationPlanner(view), view)
        self.ended: list[tuple[TransferRecord, AttemptOutcome]] = []
        self.registry = AttemptRegistry(
            self.service,
            self.storage,
            self.finisher,
            lambda record, outcome: self.ended.append((record, outcome)),
            scope,
            clock,
        )
        self.service.changed.connect(self.registry.on_changed)
        self.service.removed.connect(self.registry.on_removed)
        self.peer = FakePeerConnection()
        self.limits = RateLimits(ConfigView.fixed(LimitsConfig()), clock)

    @property
    def target(self) -> Path:
        return self.root / 'downloads' / 'track.flac'

    async def run(self, record: TransferRecord, data: bytes, *, send: int | None = None, size: int | None = None):
        """One attempt: the peer sends the first ``send`` bytes of ``data``
        (all by default) and the connection is dropped when it is not all
        """
        self.ended.clear()
        async with socket_pair() as (ours, theirs):
            self.registry.start_download(record, TICKET, len(data) if size is None else size, self.peer)  # type: ignore[arg-type]
            await eventually(lambda: record.step is AttemptStep.AWAITING_CONNECTION)
            connection = FileConnection(
                ours.reader, ours.writer, username='alice', limits=self.limits, clock=self.clock
            )
            self.registry.accept_file_connection(IncomingPeer('alice', PeerKind.FILE, connection, 0, indirect=False))
            uploader = Uploader(theirs)
            offset = await uploader.start()
            if offset is not None:
                await uploader.send(data[offset:] if send is None else data[offset:send])
                if send is not None and send < len(data):
                    uploader.drop()

            await eventually(lambda: self.ended)

        return offset or 0, self.ended[-1][1]


@pytest_asyncio.fixture
async def w(tmp_path: Path, clock: ManualClock, scope: TaskScope):
    world = World(tmp_path, clock, scope)
    yield world
    await world.storage.close()


def requeue(w: World, record: TransferRecord) -> None:
    """What the retry policy does after a cut connection"""
    if record.state is not S.QUEUED:
        w.service.move(record, S.QUEUED)


class TestIntegrity:
    async def test_the_file_on_disk_is_the_file_that_was_sent(self, w: World):
        record = await w.service.add_download('alice', FILE)

        offset, outcome = await w.run(record, DATA)

        assert (offset, outcome.kind) == (0, OutcomeKind.COMPLETED)
        assert record.state is S.COMPLETE
        assert digest(w.target.read_bytes()) == digest(DATA)
        assert record.local_path == w.target
        assert list((w.root / 'downloads' / '.incomplete').iterdir()) == []

    async def test_a_download_that_was_cut_is_continued_and_the_file_is_right(self, w: World):
        record = await w.service.add_download('alice', FILE)
        offset, outcome = await w.run(record, DATA, send=1800)
        assert (offset, outcome.kind) == (0, OutcomeKind.FAILED)
        assert record.partial_size == len(DATA)
        # What was received is on disk
        assert record.incomplete_path is not None and record.incomplete_path.stat().st_size == 1800

        requeue(w, record)
        offset, outcome = await w.run(record, DATA)

        assert offset == 1800
        assert outcome.kind is OutcomeKind.COMPLETED
        assert digest(w.target.read_bytes()) == digest(DATA)

    async def test_a_file_that_changed_size_starts_again(self, w: World):
        record = await w.service.add_download('alice', FILE)
        await w.run(record, DATA, send=1800)
        assert record.state is not S.COMPLETE
        requeue(w, record)

        changed = DATA + b'one more'
        offset, outcome = await w.run(record, changed)

        assert offset == 0
        assert outcome.kind is OutcomeKind.COMPLETED
        assert digest(w.target.read_bytes()) == digest(changed)

    async def test_a_name_that_is_taken_is_not_overwritten(self, w: World):
        w.target.parent.mkdir(parents=True)
        w.target.write_bytes(b'another file')
        record = await w.service.add_download('alice', FILE)

        await w.run(record, DATA)

        assert w.target.read_bytes() == b'another file'
        assert record.local_path == w.target.parent / 'track (1).flac'
        assert record.local_path.read_bytes() == DATA

    async def test_across_file_systems(self, w: World):
        w.ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]
        record = await w.service.add_download('alice', FILE)

        await w.run(record, DATA)

        assert record.state is S.COMPLETE
        assert digest(w.target.read_bytes()) == digest(DATA)
        assert 'copy' in w.ops.calls

    async def test_the_file_is_never_at_the_target_before_it_is_whole(self, w: World):
        record = await w.service.add_download('alice', FILE)

        await w.run(record, DATA, send=3000)

        assert not w.target.exists()


class TestFaults:
    async def failed(self, w: World, error: OSError, operation: str) -> tuple[TransferRecord, AttemptOutcome]:
        record = await w.service.add_download('alice', FILE)
        w.ops.fail(operation, error)
        _, outcome = await w.run(record, DATA)
        return record, outcome

    async def test_a_disk_that_is_full_while_writing(self, w: World):
        _, outcome = await self.failed(w, OSError(errno.ENOSPC, 'no space left'), 'write')

        assert outcome.kind is OutcomeKind.FAILED
        assert outcome.failure is TransferFailure.INSUFFICIENT_SPACE

    async def test_a_disk_that_cannot_be_written_to(self, w: World):
        _, outcome = await self.failed(w, PermissionError(errno.EACCES, 'denied'), 'write')

        assert (outcome.kind, outcome.failure) == (OutcomeKind.FAILED, TransferFailure.LOCAL_IO_ERROR)

    async def test_a_download_folder_that_cannot_be_made(self, w: World):
        _, outcome = await self.failed(w, PermissionError(errno.EACCES, 'denied'), 'makedirs')

        assert (outcome.kind, outcome.failure) == (OutcomeKind.FAILED, TransferFailure.LOCAL_IO_ERROR)

    async def test_a_read_only_file_system(self, w: World):
        _, outcome = await self.failed(w, OSError(errno.EROFS, 'read-only file system'), 'open_new')

        assert (outcome.kind, outcome.failure) == (OutcomeKind.FAILED, TransferFailure.LOCAL_IO_ERROR)

    async def test_not_enough_room_before_the_first_byte(self, w: World):
        w.ops.free_space = lambda path: 10  # type: ignore[method-assign]
        record = await w.service.add_download('alice', FILE)

        _, outcome = await w.run(record, DATA)

        assert outcome.failure is TransferFailure.INSUFFICIENT_SPACE
        assert not outcome.progressed
        assert not w.target.exists()

    async def test_a_finalisation_that_fails_keeps_the_data_for_a_later_try(self, w: World):
        record, outcome = await self.failed(w, OSError(errno.EIO, 'input/output error'), 'link')

        assert (outcome.kind, outcome.failure) == (OutcomeKind.FAILED, TransferFailure.LOCAL_IO_ERROR)
        assert record.state is not S.COMPLETE
        assert record.incomplete_path is not None and record.incomplete_path.stat().st_size == len(DATA)
        assert not w.target.exists()

    async def test_a_later_try_after_a_failed_finalisation_does_not_ask_the_peer_for_data(self, w: World):
        record, _ = await self.failed(w, OSError(errno.EIO, 'input/output error'), 'link')
        requeue(w, record)

        offset, outcome = await w.run(record, DATA)

        assert offset == len(DATA)
        assert outcome.kind is OutcomeKind.COMPLETED
        assert digest(w.target.read_bytes()) == digest(DATA)

    @pytest.mark.skipif(sys.platform == 'win32', reason="Windows does not delete a file that is open")
    async def test_a_partial_file_that_was_deleted_during_the_download(self, w: World):
        record = await w.service.add_download('alice', FILE)
        async with socket_pair() as (ours, theirs):
            w.registry.start_download(record, TICKET, len(DATA), w.peer)  # type: ignore[arg-type]
            await eventually(lambda: record.step is AttemptStep.AWAITING_CONNECTION)
            connection = FileConnection(ours.reader, ours.writer, username='alice', limits=w.limits, clock=w.clock)
            w.registry.accept_file_connection(IncomingPeer('alice', PeerKind.FILE, connection, 0, indirect=False))
            uploader = Uploader(theirs)
            await uploader.start()
            await uploader.send(DATA[:1000])
            await eventually(lambda: record.bytes_transferred == 1000)
            assert record.incomplete_path is not None
            record.incomplete_path.unlink()
            await uploader.send(DATA[1000:])
            await eventually(lambda: w.ended)

        # The descriptor is still open, so the bytes arrived, but the name
        # is gone: no file is made up and nothing is reported as complete
        assert w.ended[-1][1].kind is OutcomeKind.FAILED
        assert record.state is not S.COMPLETE
        assert not w.target.exists()


class TestTransferIdReuse:
    async def test_the_leftover_of_a_removed_transfer_is_not_taken_by_a_new_one(self, w: World):
        first = await w.service.add_download('alice', FILE)
        await w.run(first, DATA, send=2000)
        assert first.incomplete_path is not None
        stale = first.incomplete_path
        w.service.remove(first)

        second = await w.service.add_download('alice', FILE)
        _, outcome = await w.run(second, DATA)

        assert second.id != first.id
        assert outcome.kind is OutcomeKind.COMPLETED
        assert digest(w.target.read_bytes()) == digest(DATA)
        assert second.incomplete_path is None
        # The leftover is the cleanup's, and only the cleanup's
        assert stale.stat().st_size == 2000
        await w.finisher.cleanup()
        assert not stale.exists()
