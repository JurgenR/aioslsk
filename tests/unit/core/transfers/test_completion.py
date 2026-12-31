"""When a transfer is complete: after the row is on disk, not before"""

import asyncio
import errno
from pathlib import Path

import pytest
import pytest_asyncio

from aioslsk._core.storage.finaliser import FinalisationRecord, Phase, Strategy
from aioslsk._core.transfers.record import InvalidTransition, TransferRecord
from aioslsk._model.enums import TransferFailure, TransferState
from aioslsk._model.errors import StoreError
from aioslsk._model.events import TransferStateChanged
from aioslsk._model.transfers import FailureInfo
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import DATA, INSTALL, FinisherSetup
from tests.waiting import let_the_loop_run, until_reached

S = TransferState


@pytest_asyncio.fixture
async def s(tmp_path: Path, clock: ManualClock, scope: TaskScope):
    setup = FinisherSetup(tmp_path, clock, scope)
    yield setup
    await setup.storage.close()


def completions(s: FinisherSetup) -> list[object]:
    return [e for e in s.published if isinstance(e, TransferStateChanged) and e.snapshot.state is S.COMPLETE]


class TestOrder:
    async def test_nobody_is_told_before_the_row_is_on_disk(self, s: FinisherSetup):
        record = await s.download()
        reached = asyncio.Event()
        release = asyncio.Event()
        seen: list[tuple[TransferState, int]] = []

        async def gate(row) -> None:
            if row.state is S.COMPLETE:
                seen.append((record.state, len(completions(s))))
                reached.set()
                await release.wait()

        s.store.write_through_hook = gate
        completing = asyncio.ensure_future(s.runtime.downloads.finalise(record))
        await until_reached(reached, completing)

        # The row is being written: the transfer still is what it was
        assert record.state is S.TRANSFERRING
        assert completions(s) == []
        assert seen == [(S.TRANSFERRING, 0)]

        release.set()
        await completing

        assert record.state is S.COMPLETE
        assert len(completions(s)) == 1

    async def test_the_row_that_is_written_through_is_the_completed_one(self, s: FinisherSetup):
        record = await s.download()

        await s.runtime.downloads.finalise(record)

        row = s.store.durable[-1]
        assert (row.state, row.local_path, row.finalisation) == (S.COMPLETE, str(s.target), None)
        assert (row.incomplete_path, row.partial_size) == (None, None)

    async def test_a_failed_write_changes_nothing_and_tells_nobody(self, s: FinisherSetup):
        record = await s.download()

        def fail(row) -> None:
            if row.state is S.COMPLETE:
                raise StoreError("the disk is full")

        s.store.write_through_hook = fail

        with pytest.raises(OSError) as caught:
            await s.runtime.downloads.finalise(record)

        assert caught.value.errno == errno.EIO
        assert record.state is S.TRANSFERRING
        assert completions(s) == []
        assert record.data.local_path is None
        assert record.data.partial_size == len(DATA)
        # The file is in its place and the partial data is still there
        assert s.target.read_bytes() == DATA
        assert record.data.incomplete_path is not None and record.data.incomplete_path.exists()

    async def test_a_retry_after_a_failed_write_adopts_the_file_and_completes(self, s: FinisherSetup):
        record = await s.download()
        failures = [StoreError("the disk is full")]

        def fail_once(row) -> None:
            if row.state is S.COMPLETE and failures:
                raise failures.pop()

        s.store.write_through_hook = fail_once
        with pytest.raises(OSError):
            await s.runtime.downloads.finalise(record)

        await s.runtime.downloads.finalise(record)

        assert record.state is S.COMPLETE
        assert record.data.local_path == s.target
        assert sorted(p.name for p in s.target.parent.iterdir() if p.is_file()) == ['track.flac']
        assert len(completions(s)) == 1

    async def test_a_transition_that_is_not_allowed_writes_nothing(self, s: FinisherSetup):
        record = await s.download()
        s.service.move(record, S.ABORTED)
        before = len(s.store.durable)

        with pytest.raises(InvalidTransition):
            await s.service.complete_download(record, s.target)

        assert len(s.store.durable) == before
        assert record.state is S.ABORTED

    async def test_a_transfer_that_was_removed_meanwhile_is_not_completed(self, s: FinisherSetup):
        record = await s.download()
        reached = asyncio.Event()
        release = asyncio.Event()

        async def gate(row) -> None:
            if row.state is S.COMPLETE:
                reached.set()
                await release.wait()

        s.store.write_through_hook = gate
        completing = asyncio.ensure_future(s.service.complete_download(record, s.target))
        await until_reached(reached, completing)
        s.service.remove(record)
        release.set()

        with pytest.raises(Exception, match="not there any more"):
            await completing

        assert completions(s) == []
        await let_the_loop_run()


class TestRecoveryStates:
    """A recovery that finds the file in its place catches the state up, from
    every state that it looks at, without a user's move
    """

    def reserved(self, record: TransferRecord) -> str:
        return FinalisationRecord(
            Strategy.RENAME,
            str(record.data.incomplete_path),
            None,
            str(self.target),
            len(DATA),
            Phase.TARGET_RESERVED,
            source_identity=[self.target.stat().st_dev, self.target.stat().st_ino],
            source_time=self.target.stat().st_mtime_ns,
        ).dumps()

    async def prepared(self, s: FinisherSetup, state: TransferState) -> TransferRecord:
        record = await s.download(S.QUEUED)
        assert record.data.incomplete_path is not None
        self.target = s.target
        s.target.parent.mkdir(parents=True, exist_ok=True)
        record.data.incomplete_path.rename(s.target)  # the move finished, the commit did not
        record.data.finalisation = self.reserved(record)
        if state is S.PAUSED:
            s.service.move(record, S.PAUSED)
        elif state is S.FAILED:
            s.service.move(record, S.FAILED, FailureInfo(TransferFailure.LOCAL_IO_ERROR, None, "after the move"))

        return record

    @pytest.mark.parametrize('state', [S.QUEUED, S.PAUSED, S.FAILED])
    async def test_a_finished_move_completes_the_transfer(self, s: FinisherSetup, state: TransferState):
        record = await self.prepared(s, state)

        await s.finisher.recover()

        assert record.state is S.COMPLETE
        assert record.data.local_path == s.target
        assert record.data.failure is None
        assert record.data.finalisation is None
        assert s.store.durable[-1].state is S.COMPLETE

    @pytest.mark.parametrize('state', [S.PAUSED, S.FAILED])
    async def test_a_recovery_is_the_only_way_from_there_to_complete(self, s: FinisherSetup, state: TransferState):
        record = await self.prepared(s, state)

        with pytest.raises(InvalidTransition):
            await s.service.complete_download(record, s.target)

        assert record.state is state

    @pytest.mark.parametrize('state', [S.PAUSED, S.FAILED])
    async def test_a_recovery_does_not_take_a_transfer_to_complete_from_anywhere_else(
        self, s: FinisherSetup, state: TransferState
    ):
        record = await s.download(S.QUEUED)
        s.service.move(record, S.ABORTED)

        with pytest.raises(InvalidTransition):
            await s.service.complete_download(record, s.target, recovering=True)

    @pytest.mark.parametrize('state', [S.PAUSED, S.FAILED])
    async def test_all_the_data_in_but_not_moved_leaves_a_paused_or_failed_transfer_as_it_is(
        self, s: FinisherSetup, state: TransferState
    ):
        record = await s.download(S.QUEUED)
        record.data.finalisation = FinalisationRecord(
            Strategy.RENAME, str(record.data.incomplete_path), None, str(s.target), len(DATA), Phase.TARGET_RESERVED
        ).dumps()
        if state is S.PAUSED:
            s.service.move(record, S.PAUSED)
        else:
            s.service.move(record, S.FAILED, FailureInfo(TransferFailure.LOCAL_IO_ERROR, None, "x"))

        await s.finisher.recover()

        assert record.state is state
        assert not s.target.exists()

    @pytest.mark.parametrize('stays', [False, True])
    async def test_the_leftovers_go_at_once_or_with_the_cleanup(self, s: FinisherSetup, stays: bool):
        record = await s.download(S.QUEUED)
        assert record.data.incomplete_path is not None
        incomplete = record.data.incomplete_path
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.hardlink_to(incomplete)
        record.data.finalisation = FinalisationRecord(
            Strategy.LINK,
            str(incomplete),
            None,
            str(s.target),
            len(DATA),
            Phase.MOVED,
            source_identity=[incomplete.stat().st_dev, incomplete.stat().st_ino],
            source_time=incomplete.stat().st_mtime_ns,
        ).dumps()
        if stays:
            s.ops.fail('unlink', OSError(errno.EIO, 'the disk'))

        await s.finisher.recover()

        assert record.state is S.COMPLETE
        assert incomplete.exists() is stays

        await s.finisher.cleanup()

        assert not incomplete.exists()
        assert s.target.read_bytes() == DATA
        assert INSTALL  # the install id is part of the name that cleanup knows
