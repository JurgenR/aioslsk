"""Completing, aborting and recovering downloads around a storage"""

import asyncio
import errno
from pathlib import Path

import pytest
import pytest_asyncio

from aioslsk._core.transfers.destination import DestinationPlanner
from aioslsk._core.transfers.filesystem_finaliser import FinalisationRecord, Phase, Strategy
from aioslsk._core.transfers.finisher import StorageFinisher
from aioslsk._core.transfers.memory import MemoryDownloadStorage
from aioslsk._core.transfers.record import InvalidTransition, TransferRecord, snapshot_of
from aioslsk._core.transfers.service import TransferService
from aioslsk._core.transfers.storage import FileSystemDownloadStorage
from aioslsk._model.config import DownloadConfig
from aioslsk._model.transfers import FailureInfo
from aioslsk._model.enums import OnExists, TransferFailure, TransferState
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import FaultyOps, MemoryStore
from tests.waiting import eventually, let_the_loop_run, until_reached

S = TransferState
INSTALL = 'abc123'
DATA = bytes(range(256)) * 4
REMOTE = '@@m\\Artist\\Album\\track.flac'


class Setup:
    def __init__(self, root: Path, clock: ManualClock, scope: TaskScope) -> None:
        self.root = root
        self.published: list[object] = []
        self.store = MemoryStore()
        self.config = DownloadConfig(directory=root / 'downloads', min_free_space=0)
        view = ConfigView(lambda: self.config)
        self.service = TransferService(self.store, self.published.append, clock, scope, strict=True)  # type: ignore[arg-type]
        self.ops = FaultyOps()
        self.storage = FileSystemDownloadStorage(view, INSTALL, ops=self.ops, platform='linux')
        self.planner = DestinationPlanner(view)
        self.finisher = StorageFinisher(self.service, self.storage, self.planner, view)

    async def download(self, state: TransferState = S.TRANSFERRING, data: bytes | None = DATA) -> TransferRecord:
        """A download that has all its bytes"""
        record = await self.service.add_download('alice', REMOTE)
        if state in (S.CONNECTING, S.TRANSFERRING):
            self.service.move(record, S.CONNECTING)
        if state is S.TRANSFERRING:
            self.service.move(record, S.TRANSFERRING)
        if data is not None:
            writer = await self.storage.open_partial(snapshot_of(record), len(data), resume=False)
            await writer.write(data)
            await writer.close()
            self.service.set_size(record, len(data))
            self.service.set_partial(record, writer.incomplete_path, len(data), len(data))
            await self.service.save_durable(record)
        return record

    @property
    def target(self) -> Path:
        return self.root / 'downloads' / 'track.flac'


@pytest_asyncio.fixture
async def s(tmp_path: Path, clock: ManualClock, scope: TaskScope):
    setup = Setup(tmp_path, clock, scope)
    yield setup
    await setup.storage.close()


async def stopped(record: TransferRecord) -> None:
    """Nothing runs for the transfer"""


class TestComplete:
    async def test_the_file_is_put_in_place_and_the_transfer_is_complete(self, s: Setup):
        record = await s.download()
        incomplete = record.incomplete_path

        await s.finisher.complete(record)

        assert record.state is S.COMPLETE
        assert record.local_path == s.target
        assert s.target.read_bytes() == DATA
        assert incomplete is not None and not incomplete.exists()
        assert (record.incomplete_path, record.partial_size, record.finalisation) == (None, None, None)

    async def test_complete_is_stored_durably(self, s: Setup):
        record = await s.download()

        await s.finisher.complete(record)

        row = s.store.durable[-1]
        assert row.state is S.COMPLETE
        assert row.local_path == str(s.target)
        assert row.finalisation is None

    async def test_the_layout_and_the_overrides_decide_the_name(self, s: Setup):
        s.config = DownloadConfig(directory=s.config.directory, min_free_space=0, layout='{parent}')
        record = await s.download()
        record.layout_dir = 'Album'
        record.filename_override = 'Renamed.flac'

        await s.finisher.complete(record)

        assert record.local_path == s.root / 'downloads' / 'Album' / 'Renamed.flac'

    async def test_the_download_directory_of_now_is_used(self, s: Setup, tmp_path: Path):
        record = await s.download()
        s.config = DownloadConfig(directory=tmp_path / 'moved', min_free_space=0)

        await s.finisher.complete(record)

        assert record.local_path == tmp_path / 'moved' / 'track.flac'

    async def test_on_exists_is_the_one_of_now(self, s: Setup):
        s.config = DownloadConfig(directory=s.config.directory, min_free_space=0, on_exists=OnExists.OVERWRITE)
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'old')
        record = await s.download()

        await s.finisher.complete(record)

        assert s.target.read_bytes() == DATA
        assert record.local_path == s.target

    async def test_a_transfer_that_was_aborted_first_is_left_alone(self, s: Setup):
        record = await s.download()
        s.service.move(record, S.ABORTED)

        await s.finisher.complete(record)

        assert record.state is S.ABORTED
        assert not s.target.exists()
        assert record.incomplete_path is not None and record.incomplete_path.exists()

    async def test_a_transfer_that_was_paused_first_is_left_alone(self, s: Setup):
        record = await s.download()
        s.service.move(record, S.PAUSED)

        await s.finisher.complete(record)

        assert record.state is S.PAUSED

    async def test_a_transfer_that_was_removed_is_left_alone(self, s: Setup):
        record = await s.download()
        s.service.remove(record)

        await s.finisher.complete(record)

        assert not s.target.exists()

    async def test_a_download_without_partial_data(self, s: Setup):
        record = await s.download(data=None)

        with pytest.raises(OSError) as caught:
            await s.finisher.complete(record)

        assert caught.value.errno == errno.EINVAL

    async def test_a_path_that_is_not_safe_is_an_io_error(self, s: Setup):
        record = await s.download()
        record.layout_dir = '../../escape'

        with pytest.raises(OSError) as caught:
            await s.finisher.complete(record)

        assert caught.value.errno == errno.EPERM
        assert record.state is S.TRANSFERRING

    async def test_without_a_download_directory(self, s: Setup):
        record = await s.download()
        s.config = DownloadConfig()

        with pytest.raises(OSError, match="no download directory"):
            await s.finisher.complete(record)

    async def test_a_storage_that_does_not_commit_is_a_bug(self, s: Setup):
        record = await s.download()

        class Forgetful(MemoryDownloadStorage):
            async def finalise(self, *args, **kwargs):
                return None

        finisher = StorageFinisher(s.service, Forgetful(), s.planner, ConfigView(lambda: s.config))

        with pytest.raises(RuntimeError, match="without committing"):
            await finisher.complete(record)

    async def test_the_memory_storage_completes_without_a_path(self, s: Setup):
        record = await s.service.add_download('alice', 'x')
        s.service.move(record, S.CONNECTING)
        memory = MemoryDownloadStorage()
        writer = await memory.open_partial(snapshot_of(record), 5, resume=False)
        await writer.write(b'hello')
        s.service.set_partial(record, None, 5, 5)
        s.config = DownloadConfig()  # no download directory: there is no file
        finisher = StorageFinisher(s.service, memory, s.planner, ConfigView(lambda: s.config))

        await finisher.complete(record)

        assert record.state is S.COMPLETE
        assert record.local_path is None
        assert memory.data(record.id) == b'hello'


class TestLock:
    """Whoever takes the lock of the transfer first wins"""

    async def test_a_finalisation_that_holds_the_lock_makes_the_abort_wait_and_fail(self, s: Setup):
        record = await s.download()
        inside = asyncio.Event()
        release = asyncio.Event()
        original = s.storage.finalise

        async def slow(*args, **kwargs):
            inside.set()
            await release.wait()
            return await original(*args, **kwargs)

        s.storage.finalise = slow  # type: ignore[method-assign]
        completing = asyncio.ensure_future(s.finisher.complete(record))
        await until_reached(inside, completing)

        aborting = asyncio.ensure_future(s.finisher.abort(record, stopped))
        await let_the_loop_run()
        assert not aborting.done()

        release.set()
        await completing
        with pytest.raises(InvalidTransition):
            await aborting

        assert record.state is S.COMPLETE
        assert s.target.read_bytes() == DATA  # a completed file is never deleted

    async def test_an_abort_that_holds_the_lock_makes_the_finalisation_do_nothing(self, s: Setup):
        record = await s.download()
        inside = asyncio.Event()
        release = asyncio.Event()

        async def slow_stop(record: TransferRecord) -> None:
            inside.set()
            await release.wait()

        aborting = asyncio.ensure_future(s.finisher.abort(record, slow_stop))
        await until_reached(inside, aborting)
        completing = asyncio.ensure_future(s.finisher.complete(record))
        await let_the_loop_run()
        assert not completing.done()

        release.set()
        await aborting
        await completing

        assert record.state is S.ABORTED
        assert not s.target.exists()
        assert record.incomplete_path is None

    async def test_the_lock_is_free_afterwards(self, s: Setup):
        record = await s.download()

        await s.finisher.complete(record)

        assert not s.service.lock(record).locked()

    async def test_the_lock_is_free_after_a_failure(self, s: Setup):
        record = await s.download()
        s.ops.fail('link', OSError(errno.EIO, 'input/output error'))

        with pytest.raises(OSError):
            await s.finisher.complete(record)

        assert not s.service.lock(record).locked()
        assert record.state is S.TRANSFERRING

    async def test_the_lock_goes_with_the_transfer(self, s: Setup):
        record = await s.download()
        lock = s.service.lock(record)

        s.service.remove(record)

        assert s.service.lock(record) is not lock


class TestAbort:
    async def test_the_partial_data_is_deleted(self, s: Setup):
        record = await s.download()
        incomplete = record.incomplete_path
        assert incomplete is not None and incomplete.exists()

        await s.finisher.abort(record, stopped)

        assert record.state is S.ABORTED
        assert not incomplete.exists()
        assert (record.incomplete_path, record.partial_size, record.bytes_transferred) == (None, None, 0)

    async def test_the_attempt_is_stopped_before_the_data_goes(self, s: Setup):
        record = await s.download()
        order: list[str] = []

        def present(record: TransferRecord) -> bool:
            return record.incomplete_path is not None and record.incomplete_path.exists()

        async def stop(record: TransferRecord) -> None:
            order.append(f'stop {record.state.value} {present(record)}')
            await asyncio.sleep(0)

        await s.finisher.abort(record, stop)

        assert order == ['stop aborted True']

    async def test_a_completed_download_cannot_be_aborted_and_keeps_its_file(self, s: Setup):
        record = await s.download()
        await s.finisher.complete(record)

        with pytest.raises(InvalidTransition):
            await s.finisher.abort(record, stopped)

        assert record.state is S.COMPLETE
        assert s.target.read_bytes() == DATA

    async def test_a_queued_download_without_data(self, s: Setup):
        record = await s.download(S.QUEUED, data=None)

        await s.finisher.abort(record, stopped)

        assert record.state is S.ABORTED

    async def test_discard_alone_keeps_the_state(self, s: Setup):
        record = await s.download(S.QUEUED)
        incomplete = record.incomplete_path
        assert incomplete is not None

        await s.finisher.discard(record)

        assert not incomplete.exists()
        assert record.state is S.QUEUED
        assert record.partial_size is None


class TestRecover:
    def write_record(self, record: TransferRecord, **fields) -> None:
        base = {
            'strategy': Strategy.PLACEHOLDER,
            'source': str(record.incomplete_path),
            'staging': None,
            'target': None,
            'expected_size': len(DATA),
            'phase': Phase.TARGET_RESERVED,
        }
        base.update(fields)
        record.finalisation = FinalisationRecord(**base).dumps()

    async def test_all_bytes_there_without_a_record_finalises_without_the_peer(self, s: Setup):
        record = await s.download(S.QUEUED)

        await s.finisher.recover()

        assert record.state is S.COMPLETE
        assert s.target.read_bytes() == DATA

    async def test_some_of_the_bytes_there_is_left_for_the_normal_flow(self, s: Setup):
        record = await s.download(S.QUEUED, data=DATA[:10])
        s.service.set_partial(record, record.incomplete_path, len(DATA), 10)

        await s.finisher.recover()

        assert record.state is S.QUEUED
        assert record.incomplete_path is not None and record.incomplete_path.exists()

    async def test_a_move_that_finished_completes_the_transfer(self, s: Setup):
        record = await s.download(S.QUEUED)
        assert record.incomplete_path is not None
        record.incomplete_path.rename(s.target)
        self.write_record(record, target=str(s.target))

        await s.finisher.recover()

        assert record.state is S.COMPLETE
        assert record.local_path == s.target
        assert record.finalisation is None
        assert s.store.durable[-1].state is S.COMPLETE

    async def test_a_record_that_cannot_be_read_fails_the_transfer_and_deletes_nothing(self, s: Setup):
        record = await s.download(S.QUEUED)
        record.finalisation = '{broken'

        await s.finisher.recover()

        assert record.state is S.FAILED
        assert record.failure is not None
        assert record.failure.reason is TransferFailure.LOCAL_IO_ERROR
        assert "finalisation interrupted" in record.failure.message
        assert record.finalisation is None
        assert any(s.root.rglob('*track.flac'))

    async def test_data_that_is_gone_fails_the_transfer(self, s: Setup):
        record = await s.download(S.QUEUED)
        assert record.incomplete_path is not None
        record.incomplete_path.unlink()
        self.write_record(record, target=str(s.target))

        await s.finisher.recover()

        assert record.state is S.FAILED
        assert s.store.rows[record.id].finalisation is None
        assert s.store.durable[-1].state is S.FAILED

    async def test_a_finalisation_that_fails_again_fails_the_transfer(self, s: Setup):
        record = await s.download(S.QUEUED)
        s.ops.fail('link', OSError(errno.EIO, 'input/output error'))

        await s.finisher.recover()

        assert record.state is S.FAILED
        assert record.failure is not None
        assert "finalisation interrupted" in record.failure.message

    async def test_a_transfer_that_is_not_in_a_state_to_recover_is_left_alone(self, s: Setup):
        record = await s.download(S.QUEUED)
        s.service.move(record, S.ABORTED)

        await s.finisher.recover()

        assert record.state is S.ABORTED
        assert not s.target.exists()

    async def test_other_downloads_are_not_touched(self, s: Setup):
        other = await s.service.add_download('bob', 'x')

        await s.finisher.recover()

        assert other.state is S.QUEUED


class TestCleanup:
    async def test_what_downloads_that_are_over_left_goes(self, s: Setup):
        kept = await s.download(S.QUEUED)
        failed = await s.service.add_download('alice', 'f')
        s.service.move(failed, S.CONNECTING)
        failed_data = s.root / 'downloads' / '.incomplete' / f'{INSTALL}-{failed.id}-f'
        failed_data.write_bytes(b'x')
        s.service.move(failed, S.FAILED, FailureInfo(TransferFailure.INSUFFICIENT_SPACE, None, 'x'))
        gone = s.root / 'downloads' / '.incomplete' / f'{INSTALL}-99-gone'
        gone.write_bytes(b'x')

        await s.finisher.cleanup()

        assert kept.incomplete_path is not None and kept.incomplete_path.exists()
        assert failed_data.exists()  # a failed download can be resumed
        assert not gone.exists()

    async def test_the_data_of_an_aborted_download_goes(self, s: Setup):
        record = await s.download(S.QUEUED)
        incomplete = record.incomplete_path
        s.service.move(record, S.ABORTED)

        await s.finisher.cleanup()

        assert incomplete is not None and not incomplete.exists()

    async def test_the_leftover_of_a_complete_download_goes(self, s: Setup):
        record = await s.download()
        incomplete = record.incomplete_path
        assert incomplete is not None
        await s.finisher.complete(record)
        incomplete.write_bytes(b'left behind by a crash after the commit')

        await s.finisher.cleanup()

        assert not incomplete.exists()
        assert s.target.read_bytes() == DATA

    async def test_it_waits_for_nothing(self, s: Setup):
        await s.finisher.cleanup()
        await eventually(lambda: True)
