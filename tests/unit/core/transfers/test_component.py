"""The transfers as the client builds them, and what a handle does with them"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import errno
from pathlib import Path
from typing import Any, ClassVar

import pytest
import pytest_asyncio

from aioslsk._core.transfers.component import Transfers
from aioslsk._core.transfers.downloads.placement import QUEUE_BATCH
from aioslsk._core.storage.memory import MemoryDownloadStorage
from aioslsk._core.transfers.record import InvalidTransition, TransferRecord, phase_for
from aioslsk._core.transfers.service import StaleTransferError
from aioslsk._core.storage.filesystem import FileSystemDownloadStorage
from aioslsk._model.config import DownloadConfig, TransferConfig
from aioslsk._model.enums import TransferFailure, TransferState
from aioslsk._model.errors import ClientStoppedError, StoreError, UnsafeDownloadPathError
from aioslsk._model.events import Event, TransferStateChanged
from aioslsk._model.transfers import FailureInfo, RetryInfo
from aioslsk._store.db import Database
from aioslsk._store.transfer_store import TransferStore
from aioslsk._transport.requests import RequestRegistry
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel
from tests.unit.core.transfers.helpers import Crash, FakeUsers, FaultyOps, MemoryStore, make_ports
from tests.unit.transport.helpers import FakeConnection
from tests.waiting import let_the_loop_run, until_reached

S = TransferState
INSTALL = 'abc123'
REMOTE = '@@m\\Artist\\Album\\track.flac'
DATA = bytes(range(256)) * 8


class FakePeers:
    async def send(self, username: str, *messages: object) -> None:
        pass


class Rig:
    def __init__(
        self,
        root: Path,
        clock: ManualClock,
        scope: TaskScope,
        storage: object | None = None,
        *,
        store: MemoryStore | None = None,
        use_links: bool = True,
    ) -> None:
        self.root = root
        self.store = store if store is not None else MemoryStore()
        self.published: list[Event] = []
        self.ops = FaultyOps()
        self.config = TransferConfig(download=DownloadConfig(directory=root / 'downloads', min_free_space=0))
        view = ConfigView(lambda: self.config)
        self.storage = (
            storage
            if storage is not None
            else FileSystemDownloadStorage(
                view.select(lambda c: c.download), INSTALL, ops=self.ops, platform='linux', use_links=use_links
            )
        )
        self.requests = RequestRegistry(strict=True)
        self.transfers = Transfers(
            self.store,  # type: ignore[arg-type]
            self.published.append,
            clock,
            scope,
            view,
            FakeUsers(),
            FakePeers(),
            self.requests,
            make_ports(),
            self.storage,  # type: ignore[arg-type]
        )

    @property
    def target(self) -> Path:
        return self.root / 'downloads' / 'track.flac'

    async def download(self, state: TransferState = S.TRANSFERRING, *, data: bytes | None = DATA) -> TransferRecord:
        """A download that is in ``state`` and, with ``data``, has all of it"""
        record = await self.transfers.placement.download('alice', REMOTE)
        service = self.transfers.service
        if state in (S.CONNECTING, S.TRANSFERRING):
            self.transfers.runtime.workflow(record).move(record, S.CONNECTING)
        if state is S.TRANSFERRING:
            self.transfers.runtime.workflow(record).move(record, S.TRANSFERRING)
        if data is not None:
            writer = await self.storage.open_partial(service.snapshot(record), len(data), resume=False)  # type: ignore[attr-defined]
            await writer.write(data)
            await writer.close()
            service.set_size(record, len(data))
            service.set_partial(record, writer.incomplete_path, len(data), len(data))
            await service.save_durable(record)

        return record


@pytest_asyncio.fixture
async def rig(tmp_path: Path, clock: ManualClock, scope: TaskScope):
    rig = Rig(tmp_path, clock, scope)
    yield rig
    await rig.transfers.stop()
    await rig.storage.close()  # type: ignore[attr-defined]


class TestFolder:
    @staticmethod
    def paths(count: int) -> list[str]:
        return [f'Music\\Album\\{index}.flac' for index in range(count)]

    async def test_the_files_are_queued_in_order(self, rig: Rig):
        queued: list[TransferRecord] = []
        paths = self.paths(2 * QUEUE_BATCH + 1)

        await rig.transfers.placement.download_files('alice', paths, 1, queued.extend, directory='new')

        assert [record.remote_path for record in queued] == paths
        assert [record.id for record in queued] == sorted(record.id for record in queued)
        destination = rig.transfers.service.snapshot(queued[0]).destination
        assert destination == rig.root / 'downloads' / 'new' / 'Album' / '0.flac'

    async def test_a_folder_that_was_downloaded_before_keeps_its_name(self, rig: Rig):
        """The next time there is another folder that would like to have it"""
        await rig.transfers.placement.download_files('alice', ['Music\\Album\\Disc:1\\a.flac'], 1, lambda records: None)
        await rig.transfers.placement.download_files('bob', ['Music\\Album\\Disc?1\\a.flac'], 1, lambda records: None)
        queued: list[TransferRecord] = []

        await rig.transfers.placement.download_files(
            'alice',
            [f'Music\\Album\\{path}.flac' for path in ('Disc:1\\a', 'Disc:1\\b', 'Disc_1\\a')],
            1,
            queued.extend,
        )

        places = [rig.transfers.service.snapshot(record).destination for record in queued]
        album = rig.root / 'downloads' / 'Album'
        assert places == [album / 'Disc_1' / 'a.flac', album / 'Disc_1' / 'b.flac', album / 'Disc_1 (1)' / 'a.flac']

    async def test_two_at_the_same_time_do_not_share_a_folder(self, rig: Rig):
        first: list[TransferRecord] = []
        second: list[TransferRecord] = []

        await asyncio.gather(
            rig.transfers.placement.download_files('alice', ['Music\\Album\\Disc:1\\a.flac'], 1, first.extend),
            rig.transfers.placement.download_files('alice', ['Music\\Album\\Disc_1\\b.flac'], 1, second.extend),
        )

        places = [rig.transfers.service.snapshot(record).destination for record in (*first, *second)]
        album = rig.root / 'downloads' / 'Album'
        assert places == [album / 'Disc_1' / 'a.flac', album / 'Disc_1 (1)' / 'b.flac']
        assert len(rig.transfers.placement._folders) == 0

    async def test_who_leaves_makes_place_for_the_next(
        self, rig: Rig, scope: TaskScope, monkeypatch: pytest.MonkeyPatch
    ):
        """Another user does not wait at all"""
        insert = rig.store.insert
        reached, release = asyncio.Event(), asyncio.Event()

        async def waiting(transfer: Any) -> Any:
            if transfer.remote_path.endswith('first.flac'):
                reached.set()
                await release.wait()

            return await insert(transfer)

        monkeypatch.setattr(rig.store, 'insert', waiting)
        queued: list[TransferRecord] = []

        def download(username: str, name: str) -> asyncio.Task[None]:
            paths = [f'Music\\Album\\{name}.flac']
            return scope.spawn(rig.transfers.placement.download_files(username, paths, 1, queued.extend), name=name)

        first = download('alice', 'first')
        await until_reached(reached, first)
        second, third = download('alice', 'second'), download('alice', 'third')
        await download('bob', 'other')
        await let_the_loop_run()
        assert [record.username for record in queued] == ['bob']

        second.cancel()
        first.cancel()
        release.set()
        await asyncio.wait([first, second, third])

        assert first.cancelled() and second.cancelled()
        names = [record.remote_path.rpartition('\\')[2] for record in queued]
        assert names == ['other.flac', 'first.flac', 'third.flac']

    async def test_a_download_that_exists_stays_as_it_is(self, rig: Rig):
        existing = await rig.transfers.placement.download('alice', self.paths(1)[0], filename='mine')
        queued: list[TransferRecord] = []

        await rig.transfers.placement.download_files('alice', self.paths(2), 1, queued.extend)

        assert queued[0] is existing and existing.data.filename_override == 'mine'
        assert len(queued) == len(rig.transfers.service) == 2

    async def test_a_failure_half_way(self, rig: Rig, monkeypatch: pytest.MonkeyPatch):
        insert = rig.store.insert
        fails_at = QUEUE_BATCH + 3

        async def failing(transfer: Any) -> Any:
            if transfer.remote_path.endswith(f'\\{fails_at}.flac'):
                raise StoreError('disk full')

            return await insert(transfer)

        monkeypatch.setattr(rig.store, 'insert', failing)
        queued: list[TransferRecord] = []

        with pytest.raises(StoreError, match='disk full'):
            await rig.transfers.placement.download_files('alice', self.paths(3 * QUEUE_BATCH), 1, queued.extend)

        # The others of the same batch are there, and nothing after it
        assert len(queued) == 2 * QUEUE_BATCH - 1
        assert set(queued) == set(rig.transfers.service)

    async def test_who_leaves_knows_everything_that_is_queued(
        self, rig: Rig, scope: TaskScope, monkeypatch: pytest.MonkeyPatch
    ):
        insert = rig.store.insert
        reached, release = asyncio.Event(), asyncio.Event()

        async def waiting(transfer: Any) -> Any:
            if transfer.remote_path.endswith(f'\\{QUEUE_BATCH}.flac'):
                reached.set()
                await release.wait()

            return await insert(transfer)

        monkeypatch.setattr(rig.store, 'insert', waiting)
        queued: list[TransferRecord] = []
        task = scope.spawn(
            rig.transfers.placement.download_files('alice', self.paths(3 * QUEUE_BATCH), 1, queued.extend), name='folder'
        )
        await reached.wait()
        task.cancel()
        await let_the_loop_run()
        left_early = task.done()
        release.set()
        await asyncio.wait([task])

        assert task.cancelled() and not left_early
        assert len(queued) == 2 * QUEUE_BATCH
        assert set(queued) == set(rig.transfers.service)

    async def test_who_leaves_a_real_database(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope, monkeypatch: pytest.MonkeyPatch
    ):
        """What it was told of is what is there after a restart"""
        database = Database(ConfigView.fixed(tmp_path / 'data'))
        await database.open()
        store = TransferStore(database)
        insert = store.insert
        reached = asyncio.Event()

        async def noticing(transfer: Any) -> Any:
            if transfer.remote_path.endswith(f'\\{QUEUE_BATCH}.flac'):
                reached.set()

            return await insert(transfer)

        monkeypatch.setattr(store, 'insert', noticing)
        rig = Rig(tmp_path, clock, scope, store=store)  # type: ignore[arg-type]
        queued: list[TransferRecord] = []
        try:
            task = scope.spawn(
                rig.transfers.placement.download_files('alice', self.paths(3 * QUEUE_BATCH), 1, queued.extend), name='folder'
            )
            await reached.wait()
            task.cancel()
            await asyncio.wait([task])

            assert task.cancelled()
            assert len(queued) == 2 * QUEUE_BATCH
            assert {stored.id for stored in await store.load()} == {record.id for record in queued}

        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]
            await database.close()

    async def test_the_client_stops_half_way(self, rig: Rig, scope: TaskScope, monkeypatch: pytest.MonkeyPatch):
        insert = rig.store.insert
        reached, release = asyncio.Event(), asyncio.Event()

        async def waiting(transfer: Any) -> Any:
            if transfer.remote_path.endswith(f'\\{QUEUE_BATCH}.flac'):
                reached.set()
                await release.wait()

            return await insert(transfer)

        monkeypatch.setattr(rig.store, 'insert', waiting)
        queued: list[TransferRecord] = []
        paths = self.paths(3 * QUEUE_BATCH)

        async def download() -> None:
            with pytest.raises(ClientStoppedError):
                await rig.transfers.placement.download_files('alice', paths, 1, queued.extend)

        task = scope.spawn(download(), name='folder')
        await reached.wait()
        stopping = scope.spawn(rig.transfers.stop(), name='stop')
        await let_the_loop_run()
        release.set()
        await stopping
        await task

        assert len(queued) <= 2 * QUEUE_BATCH
        assert set(queued) == set(rig.transfers.service)

    @pytest.mark.parametrize('directory', ['../up', '/a\0b'])
    async def test_a_directory_that_cannot_be_used(self, rig: Rig, directory: str):
        with pytest.raises(UnsafeDownloadPathError):
            rig.transfers.placement.check_directory(directory)

    async def test_without_a_download_directory(self, rig: Rig, tmp_path: Path):
        rig.config = replace(rig.config, download=DownloadConfig())
        with pytest.raises(ValueError, match='download directory'):
            rig.transfers.placement.check_directory(None)

        rig.transfers.placement.check_directory(tmp_path)


class TestDownload:
    async def test_a_download_is_queued_with_where_it_goes(self, rig: Rig):
        record = await rig.transfers.placement.download('alice', REMOTE, directory='albums', filename='x.flac')

        assert record.state is S.QUEUED
        assert (record.data.directory_override, record.data.filename_override) == ('albums', 'x.flac')
        assert rig.transfers.service.snapshot(record).destination == rig.root / 'downloads' / 'albums' / 'x.flac'

    async def test_the_destination_follows_the_settings_of_the_moment(self, rig: Rig, tmp_path: Path):
        record = await rig.transfers.placement.download('alice', REMOTE)
        assert rig.transfers.service.snapshot(record).destination == rig.target

        rig.config = replace(rig.config, download=replace(rig.config.download, directory=tmp_path / 'other'))

        assert rig.transfers.service.snapshot(record).destination == tmp_path / 'other' / 'track.flac'

    async def test_an_existing_download_is_returned_as_it_is(self, rig: Rig):
        first = await rig.transfers.placement.download('alice', REMOTE)
        second = await rig.transfers.placement.download('alice', REMOTE, directory='elsewhere', paused=True)

        assert second is first
        assert (first.state, first.data.directory_override) == (S.QUEUED, None)

    async def test_a_paused_download_starts_paused(self, rig: Rig):
        record = await rig.transfers.placement.download('alice', REMOTE, paused=True)

        assert record.state is S.PAUSED

    async def test_a_directory_that_leaves_the_download_directory_is_refused(self, rig: Rig):
        with pytest.raises(UnsafeDownloadPathError):
            await rig.transfers.placement.download('alice', REMOTE, directory='../x')

        assert len(rig.transfers.service) == 0

    async def test_without_a_download_directory_it_is_a_mistake(self, rig: Rig):
        rig.config = TransferConfig()

        with pytest.raises(ValueError, match='download directory'):
            await rig.transfers.placement.download('alice', REMOTE)
        record = await rig.transfers.placement.download('alice', REMOTE, directory=rig.root / 'absolute')

        assert record.data.directory_override == str(rig.root / 'absolute')

    async def test_a_storage_without_files_needs_no_directory(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig = Rig(tmp_path, clock, scope, storage=MemoryDownloadStorage())
        rig.config = TransferConfig()

        record = await rig.transfers.placement.download('alice', REMOTE)

        assert record.state is S.QUEUED
        await rig.transfers.stop()


class TestPlaceInQueue:
    async def test_a_newer_position_is_not_overwritten_by_the_older_reply(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        task = asyncio.ensure_future(rig.transfers.runtime.downloads.request_place_in_queue(record))
        await let_the_loop_run()
        connection = FakeConnection(Channel.PEER, 'alice')
        requester = rig.transfers.runtime.downloads

        # Two replies in one write: the handler runs for both before the
        # caller that waits for the first one runs again
        requester.peer_told_place(record, 9)
        rig.requests.resolve(m.PeerPlaceInQueueReply.Request(REMOTE, 9), connection)  # type: ignore[arg-type]
        requester.peer_told_place(record, 5)

        assert await task == 9
        assert record.queue is not None and record.queue.position == 5


class TestPauseAndResume:
    async def test_a_queued_download_is_paused_and_resumed(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)

        await rig.transfers.runtime.pause(record)
        assert record.state is S.PAUSED
        await rig.transfers.runtime.downloads.resume(record)

        assert record.state is S.QUEUED

    async def test_a_pause_cancels_the_delay_of_a_retry_in_the_event_and_the_row(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        rig.transfers.service.set_retry(record, RetryInfo(2, datetime(2030, 1, 1, tzinfo=timezone.utc)))
        rig.published.clear()

        await rig.transfers.runtime.pause(record)

        assert record.data.retry.next_attempt_at is None
        assert record.data.retry.attempts == 2
        [event] = [e for e in rig.published if isinstance(e, TransferStateChanged)]
        assert event.snapshot.retry.next_attempt_at is None
        assert rig.store.rows[record.id].retry_next_at is None

    async def test_pausing_twice_is_one_pause(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)

        await rig.transfers.runtime.pause(record)
        await rig.transfers.runtime.pause(record)

        assert record.state is S.PAUSED

    async def test_resuming_what_runs_does_nothing(self, rig: Rig):
        record = await rig.download(S.TRANSFERRING, data=None)

        await rig.transfers.runtime.downloads.resume(record)

        assert record.state is S.TRANSFERRING

    async def test_a_failed_download_is_resumed(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        from aioslsk._model.enums import TransferFailure
        from aioslsk._model.transfers import FailureInfo

        rig.transfers.runtime.workflow(record).move(
            record, S.FAILED, FailureInfo(TransferFailure.REMOTE_REJECTED, 'no', 'refused')
        )
        await rig.transfers.runtime.downloads.resume(record)

        assert (record.state, record.data.failure) == (S.QUEUED, None)

    @pytest.mark.parametrize('state', [S.COMPLETE, S.ABORTED])
    async def test_a_download_that_is_over_is_not_resumed(self, rig: Rig, state: TransferState):
        record = await rig.download(S.QUEUED, data=None)
        rig.transfers.runtime.workflow(record).move(record, S.ABORTED)
        if state is S.COMPLETE:
            record.data.phase = phase_for(S.COMPLETE)

        with pytest.raises(InvalidTransition):
            await rig.transfers.runtime.downloads.resume(record)

    async def test_a_download_that_is_over_is_not_paused(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        rig.transfers.runtime.workflow(record).move(record, S.ABORTED)

        with pytest.raises(InvalidTransition):
            await rig.transfers.runtime.pause(record)


class TestAbortAndRemove:
    async def test_abort_deletes_what_was_received(self, rig: Rig):
        record = await rig.download()
        partial = record.data.incomplete_path
        assert partial is not None and partial.exists()

        await rig.transfers.runtime.abort(record)

        assert record.state is S.ABORTED
        assert not partial.exists()

    async def test_aborting_twice_is_one_abort(self, rig: Rig):
        record = await rig.download()

        await rig.transfers.runtime.abort(record)
        await rig.transfers.runtime.abort(record)

        assert record.state is S.ABORTED

    async def test_a_complete_download_cannot_be_aborted_and_keeps_its_file(self, rig: Rig):
        record = await rig.download()
        await rig.transfers.runtime.downloads.finalise(record)

        with pytest.raises(InvalidTransition):
            await rig.transfers.runtime.abort(record)

        assert rig.target.read_bytes() == DATA

    async def test_remove_aborts_and_forgets(self, rig: Rig):
        record = await rig.download()
        partial = record.data.incomplete_path
        assert partial is not None

        await rig.transfers.runtime.remove(record)

        assert record.removed and not partial.exists()
        assert rig.transfers.service.get(record.id) is None

    async def test_remove_keeps_a_completed_file(self, rig: Rig):
        record = await rig.download()
        await rig.transfers.runtime.downloads.finalise(record)

        await rig.transfers.runtime.remove(record)

        assert record.removed
        assert rig.target.read_bytes() == DATA


class TestWait:
    async def test_it_returns_when_the_transfer_is_over(self, rig: Rig):
        record = await rig.download()
        waiting = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()
        assert not waiting.done()

        await rig.transfers.runtime.downloads.finalise(record)
        await waiting

        assert record.state is S.COMPLETE

    async def test_it_returns_at_once_for_a_transfer_that_is_over(self, rig: Rig):
        record = await rig.download()
        await rig.transfers.runtime.downloads.finalise(record)

        await rig.transfers.runtime.wait(record)

    async def test_a_removal_ends_it(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        waiting = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()

        await rig.transfers.runtime.remove(record)

        with pytest.raises(StaleTransferError):
            await waiting

    async def test_stopping_ends_it(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        waiting = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()

        await rig.transfers.stop()

        with pytest.raises(ClientStoppedError):
            await waiting

    async def test_a_cancelled_wait_leaves_nothing_behind(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        waiting = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()

        waiting.cancel()
        await asyncio.wait([waiting])

        assert rig.transfers.runtime._waiting == {}


class TestStop:
    async def test_what_runs_is_queued_again(self, rig: Rig):
        running = await rig.download(S.TRANSFERRING)
        connecting = await rig.transfers.placement.download('bob', REMOTE)
        rig.transfers.runtime.workflow(connecting).move(connecting, S.CONNECTING)
        paused = await rig.transfers.placement.download('carol', REMOTE, paused=True)

        await rig.transfers.stop()

        assert (running.state, connecting.state, paused.state) == (S.QUEUED, S.QUEUED, S.PAUSED)
        assert running.data.partial_size == len(DATA)  # what was received is kept

    async def test_nothing_is_asked_of_the_peers_for_them(self, rig: Rig):
        record = await rig.download(S.TRANSFERRING)
        controller = rig.transfers.runtime
        controller.session_started(None)  # type: ignore[arg-type]

        await rig.transfers.stop()

        assert controller.in_flight() == 0
        assert all(r.attempt is None for r in controller.service)

    async def test_operations_after_it_are_refused(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)

        await rig.transfers.stop()

        for operation in (
            rig.transfers.runtime.pause,
            rig.transfers.runtime.downloads.resume,
            rig.transfers.runtime.abort,
            rig.transfers.runtime.remove,
        ):
            with pytest.raises(ClientStoppedError):
                await operation(record)
        with pytest.raises(ClientStoppedError):
            await rig.transfers.placement.download('alice', 'other')

    async def test_no_try_starts_after_it(self, rig: Rig):
        await rig.transfers.stop()

        assert rig.transfers.runtime.attempts._closed

    async def test_a_finalisation_that_is_under_way_is_waited_for(self, rig: Rig):
        record = await rig.download()
        reached, release = asyncio.Event(), asyncio.Event()

        async def hold(row) -> None:  # type: ignore[no-untyped-def]
            if row.state is S.COMPLETE:
                reached.set()
                await release.wait()

        rig.store.write_through_hook = hold
        completing = asyncio.ensure_future(rig.transfers.runtime.downloads.finalise(record))
        await until_reached(reached, completing)

        stopping = asyncio.ensure_future(rig.transfers.stop())
        await let_the_loop_run()
        assert not stopping.done()
        release.set()
        await completing
        await stopping

        assert record.state is S.COMPLETE  # not queued again under a finished file
        assert rig.target.read_bytes() == DATA


class TestStart:
    async def test_the_stored_transfers_are_settled_before_the_progress_starts(self, rig: Rig):
        order: list[str] = []
        transfers = rig.transfers

        async def load(**kwargs: Any) -> None:  # ruff: ignore[unused-async]
            order.append('load')

        async def recover() -> None:  # ruff: ignore[unused-async]
            order.append('recover')

        async def cleanup() -> None:  # ruff: ignore[unused-async]
            order.append('cleanup')

        transfers.service.load = load  # type: ignore[method-assign]
        transfers.runtime.downloads.finisher.recover = recover  # type: ignore[method-assign]
        transfers.runtime.downloads.finisher.cleanup = cleanup  # type: ignore[method-assign]
        transfers.progress.start = lambda: order.append('progress')  # type: ignore[method-assign]

        await transfers.start()

        assert order == ['load', 'recover', 'cleanup', 'progress']

    async def test_a_download_that_was_interrupted_before_the_commit_is_finished(
        self, rig: Rig, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        record = await rig.download()
        rig.ops.crash_at = 'before_commit'

        with pytest.raises(Crash):
            await rig.transfers.runtime.downloads.finalise(record)
        assert record.state is not S.COMPLETE

        # The next run reads what the store has
        again = Rig(tmp_path, clock, scope, store=rig.store)
        await again.transfers.start()

        restarted = again.transfers.service.get(record.id)
        assert restarted is not None
        assert restarted.state is S.COMPLETE
        assert again.target.read_bytes() == DATA
        await again.transfers.stop()
        await again.storage.close()  # type: ignore[attr-defined]


class TestFinalisationRacesWithTheHandle:
    """Pausing or resuming while the file is being put in place: whoever takes
    the lock first wins, and the file is never half done or twice there
    """

    PHASES: ClassVar[list[str]] = ['COPYING', 'STAGED', 'TARGET_RESERVED', 'MOVED']

    @pytest.mark.parametrize('operation', ['pause', 'resume'])
    @pytest.mark.parametrize('phase', PHASES)
    async def test_the_download_completes_and_there_is_one_file(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope, phase: str, operation: str
    ):
        # A link does not need to say that it was made, and the partial file is on another device, so that
        # the copy has its phases too
        rig = Rig(tmp_path, clock, scope, use_links=phase != 'MOVED')
        try:
            await self.check(rig, phase, operation)

        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def check(self, rig: Rig, phase: str, operation: str) -> None:
        rig.ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]
        record = await rig.download()
        reached, release = asyncio.Event(), asyncio.Event()

        async def hold(row) -> None:  # type: ignore[no-untyped-def]
            if row.finalisation is not None and f'"phase": "{phase}"' in row.finalisation and not reached.is_set():
                reached.set()
                await release.wait()

        rig.store.write_through_hook = hold
        completing = asyncio.ensure_future(rig.transfers.runtime.downloads.finalise(record))
        await until_reached(reached, completing)
        assert record.state is S.TRANSFERRING

        runtime = rig.transfers.runtime
        command = runtime.downloads.resume if operation == 'resume' else runtime.pause
        racing = asyncio.ensure_future(command(record))
        await let_the_loop_run()
        assert not racing.done()  # it waits for the finalisation
        release.set()
        await completing
        with pytest.raises(InvalidTransition):
            await racing

        assert record.state is S.COMPLETE
        assert record.data.local_path == rig.target
        assert rig.target.read_bytes() == DATA
        assert sorted(path.name for path in rig.target.parent.iterdir()) == ['.incomplete', 'track.flac']
        assert list((rig.target.parent / '.incomplete').iterdir()) == []

    async def test_a_pause_that_came_first_leaves_the_data_for_the_resume(self, rig: Rig):
        record = await rig.download()

        await rig.transfers.runtime.pause(record)
        await rig.transfers.runtime.downloads.finalise(record)  # the finalisation finds a transfer that is paused

        assert record.state is S.PAUSED
        assert not rig.target.exists()
        assert record.data.incomplete_path is not None and record.data.incomplete_path.read_bytes() == DATA
        await rig.transfers.runtime.downloads.resume(record)
        assert record.state is S.QUEUED


class Gate:
    """Holds the discard of the storage until it is let go"""

    def __init__(self, rig: Rig, *, fail: OSError | None = None) -> None:
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0
        self.fail = fail
        self.closed_during: list[bool] = []
        storage: Any = rig.storage
        self._real = storage.discard
        self._storage = storage
        storage.discard = self.discard

    async def discard(self, transfer: Any, log: Any) -> None:
        self.calls += 1
        self.reached.set()
        await self.release.wait()
        self.closed_during.append(self._storage._executor is None)
        if self.fail is not None:
            raise self.fail

        await self._real(transfer, log)


class TestOperationsOfTheApplication:
    """What the application asked for belongs to the client until it is done"""

    async def test_stop_waits_for_an_abort_that_is_under_way(self, rig: Rig):
        record = await rig.download()
        gate = Gate(rig)
        aborting = asyncio.ensure_future(rig.transfers.runtime.abort(record))
        await until_reached(gate.reached, aborting)

        stopping = asyncio.ensure_future(rig.transfers.stop())
        await let_the_loop_run()
        assert not stopping.done()
        gate.release.set()
        await aborting
        await stopping

        assert record.state is S.ABORTED
        assert record.data.incomplete_path is None
        assert gate.closed_during == [False]

    async def test_stop_waits_for_a_remove_that_is_under_way(self, rig: Rig):
        record = await rig.download()
        gate = Gate(rig)
        removing = asyncio.ensure_future(rig.transfers.runtime.remove(record))
        await until_reached(gate.reached, removing)

        stopping = asyncio.ensure_future(rig.transfers.stop())
        await let_the_loop_run()
        assert not stopping.done()
        gate.release.set()
        await removing
        await stopping

        assert record.removed

    async def test_stop_waits_for_an_operation_that_waits_for_the_lock(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        async with rig.transfers.service.lock(record):
            pausing = asyncio.ensure_future(rig.transfers.runtime.pause(record))
            await let_the_loop_run()
            stopping = asyncio.ensure_future(rig.transfers.stop())
            await let_the_loop_run()
            assert not pausing.done() and not stopping.done()

        await pausing
        await stopping

        assert record.state is S.PAUSED

    async def test_an_operation_that_comes_after_stop_is_refused_before_it_starts(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        await rig.transfers.stop()

        operation = rig.transfers.runtime.abort(record)
        with pytest.raises(ClientStoppedError):
            await operation

        assert record.state is S.QUEUED

    async def test_a_scope_that_closes_under_an_operation_is_a_stop(self, rig: Rig, scope: TaskScope):
        record = await rig.download()
        gate = Gate(rig)
        aborting = asyncio.ensure_future(rig.transfers.runtime.abort(record))
        await until_reached(gate.reached, aborting)

        await scope.close(1)

        with pytest.raises(ClientStoppedError):
            await aborting

    async def test_an_error_of_the_operation_is_the_error_of_the_caller(self, rig: Rig):
        record = await rig.download()
        await rig.transfers.runtime.downloads.finalise(record)

        with pytest.raises(InvalidTransition):
            await rig.transfers.runtime.abort(record)


class TestAbortThatIsCutShort:
    async def test_a_caller_that_is_cancelled_does_not_leave_the_data(self, rig: Rig):
        record = await rig.download()
        partial = record.data.incomplete_path
        gate = Gate(rig)
        aborting = asyncio.ensure_future(rig.transfers.runtime.abort(record))
        await until_reached(gate.reached, aborting)

        aborting.cancel()
        await asyncio.wait([aborting])
        assert record.state is S.ABORTED
        gate.release.set()
        await rig.transfers.stop()  # waits for what is left of the abort

        assert partial is not None and not partial.exists()
        assert record.data.incomplete_path is None

    async def test_a_discard_that_failed_is_done_by_the_next_abort(self, rig: Rig):
        record = await rig.download()
        partial = record.data.incomplete_path
        gate = Gate(rig, fail=OSError(5, 'disk'))
        gate.release.set()

        with pytest.raises(OSError, match='disk'):
            await rig.transfers.runtime.abort(record)
        assert record.state is S.ABORTED
        assert record.data.incomplete_path == partial and partial is not None and partial.exists()

        gate.fail = None
        await rig.transfers.runtime.abort(record)

        assert not partial.exists()
        assert (record.data.incomplete_path, record.data.partial_size) == (None, None)

    async def test_remove_does_not_forget_an_aborted_transfer_whose_data_is_there(self, rig: Rig):
        record = await rig.download()
        partial = record.data.incomplete_path
        gate = Gate(rig, fail=OSError(5, 'disk'))
        gate.release.set()
        with pytest.raises(OSError, match='disk'):
            await rig.transfers.runtime.abort(record)
        gate.fail = None

        await rig.transfers.runtime.remove(record)

        assert record.removed
        assert partial is not None and not partial.exists()

    async def test_a_remove_that_fails_keeps_the_transfer(self, rig: Rig):
        record = await rig.download()
        gate = Gate(rig, fail=OSError(5, 'disk'))
        gate.release.set()

        with pytest.raises(OSError, match='disk'):
            await rig.transfers.runtime.remove(record)

        assert not record.removed
        assert rig.transfers.service.get(record.id) is record
        assert record.data.incomplete_path is not None and record.data.incomplete_path.exists()

    async def test_abort_and_remove_together_leave_nothing(self, rig: Rig):
        record = await rig.download()
        partial = record.data.incomplete_path

        await asyncio.gather(rig.transfers.runtime.abort(record), rig.transfers.runtime.remove(record))

        assert record.removed
        assert partial is not None and not partial.exists()

    async def test_aborting_again_finds_nothing_to_do(self, rig: Rig):
        record = await rig.download()
        await rig.transfers.runtime.abort(record)
        gate = Gate(rig)
        gate.release.set()

        await rig.transfers.runtime.abort(record)

        assert gate.calls == 0

    async def test_the_next_run_deletes_what_an_abort_left_in_another_folder(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig = Rig(tmp_path, clock, scope)
        other = tmp_path / 'elsewhere'
        rig.config = TransferConfig(
            download=DownloadConfig(directory=tmp_path / 'downloads', incomplete_directory=other, min_free_space=0)
        )
        record = await rig.download()
        partial = record.data.incomplete_path
        assert partial is not None and partial.parent == other
        gate = Gate(rig, fail=OSError(5, 'disk'))
        gate.release.set()
        with pytest.raises(OSError, match='disk'):
            await rig.transfers.runtime.abort(record)
        rig.config = TransferConfig(download=DownloadConfig(directory=tmp_path / 'downloads', min_free_space=0))

        again = Rig(tmp_path, clock, scope, store=rig.store)
        again.config = rig.config
        await again.transfers.start()

        assert not partial.exists()
        await again.transfers.stop()
        await again.storage.close()  # type: ignore[attr-defined]
        await rig.transfers.stop()
        await rig.storage.close()  # type: ignore[attr-defined]


class TestResumeAfterAFinalisationThatWasCutShort:
    """The file may be in its place when the finalisation reported a failure"""

    async def make(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope, error_at: str
    ) -> tuple[Rig, TransferRecord]:
        rig = Rig(tmp_path, clock, scope, use_links=False)
        record = await rig.download()
        rig.ops.fail(error_at, OSError(5, 'sync'))
        with pytest.raises(OSError, match='sync'):
            await rig.transfers.runtime.downloads.finalise(record)

        # What the attempt does with a failure of the finalisation
        rig.transfers.runtime.workflow(record).move(
            record, S.FAILED, FailureInfo(TransferFailure.LOCAL_IO_ERROR, None, 'sync')
        )
        return rig, record

    async def test_the_file_that_is_there_completes_the_transfer(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig, record = await self.make(tmp_path, clock, scope, 'fsync_dir')
        try:
            assert rig.target.exists() and record.state is S.FAILED

            await rig.transfers.runtime.downloads.resume(record)

            assert record.state is S.COMPLETE
            assert record.data.local_path == rig.target
            assert rig.target.read_bytes() == DATA
            assert sorted(path.name for path in rig.target.parent.iterdir() if path.is_file()) == ['track.flac']

        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def test_a_finalisation_that_stopped_before_the_move_is_finished_by_the_resume(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig = Rig(tmp_path, clock, scope, use_links=False)
        try:
            record = await rig.download()
            rig.ops.crash_at = 'after_intent'
            with pytest.raises(Crash):
                await rig.transfers.runtime.downloads.finalise(record)
            rig.ops.crash_at = None
            rig.transfers.runtime.workflow(record).move(
                record, S.FAILED, FailureInfo(TransferFailure.LOCAL_IO_ERROR, None, 'cut')
            )

            await rig.transfers.runtime.downloads.resume(record)

            assert record.state is S.COMPLETE
            assert rig.target.read_bytes() == DATA
            assert sorted(p.name for p in rig.target.parent.iterdir() if p.is_file()) == ['track.flac']
        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def test_a_file_that_cannot_be_explained_is_not_touched_and_fails_the_resume(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig, record = await self.make(tmp_path, clock, scope, 'fsync_dir')
        try:
            rig.target.write_bytes(b'someone else')  # not the size it has to be
            partial = record.data.incomplete_path

            with pytest.raises(InvalidTransition):
                await rig.transfers.runtime.downloads.resume(record)

            assert record.state is S.FAILED
            assert rig.target.read_bytes() == b'someone else'
            assert record.data.finalisation is None
            assert partial is None or not partial.exists() or partial.read_bytes() == DATA
        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def test_a_paused_transfer_whose_file_is_in_place_catches_up_at_the_start(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig, record = await self.make(tmp_path, clock, scope, 'fsync_dir')
        try:
            rig.transfers.runtime.workflow(record).move(record, S.QUEUED)
            rig.transfers.runtime.workflow(record).move(record, S.PAUSED)

            await rig.transfers.runtime.downloads.finisher.recover()

            assert record.state is S.COMPLETE
        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def test_a_paused_transfer_with_work_left_waits_for_the_resume(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig = Rig(tmp_path, clock, scope, use_links=False)
        try:
            record = await rig.download()
            rig.ops.crash_at = 'after_intent'
            with pytest.raises(Crash):
                await rig.transfers.runtime.downloads.finalise(record)
            rig.ops.crash_at = None
            rig.transfers.runtime.workflow(record).move(record, S.PAUSED)

            await rig.transfers.runtime.downloads.finisher.recover()
            assert record.state is S.PAUSED
            await rig.transfers.runtime.downloads.resume(record)

            assert record.state is S.COMPLETE
        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]


class TestWaitSettles:
    async def test_a_failure_that_is_resumed_at_once_still_settles_the_waiter(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        service = rig.transfers.service
        waiting = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()

        rig.transfers.runtime.workflow(record).move(
            record, S.FAILED, FailureInfo(TransferFailure.REMOTE_REJECTED, 'no', 'refused')
        )
        rig.transfers.runtime.workflow(record).move(record, S.QUEUED)
        snapshot = await waiting

        assert snapshot.state is S.FAILED
        assert snapshot.failure is not None and snapshot.failure.remote_reason == 'no'
        assert record.state is S.QUEUED

    async def test_the_waiters_get_the_same_snapshot(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        waiting = [asyncio.ensure_future(rig.transfers.runtime.wait(record)) for _ in range(3)]
        await let_the_loop_run()

        await rig.transfers.runtime.abort(record)
        results = await asyncio.gather(*waiting)

        assert results[0] is results[1] is results[2]
        assert results[0].state is S.ABORTED

    async def test_one_waiter_that_is_cancelled_does_not_touch_the_others(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        first = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        second = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()

        first.cancel()
        await asyncio.wait([first])
        await rig.transfers.runtime.abort(record)

        assert (await second).state is S.ABORTED
        assert rig.transfers.runtime._waiting == {}

    async def test_a_removal_beats_the_abort_on_its_way(self, rig: Rig):
        record = await rig.download()
        gate = Gate(rig)
        waiting = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()
        removing = asyncio.ensure_future(rig.transfers.runtime.remove(record))
        await until_reached(gate.reached, removing)
        await let_the_loop_run()
        assert not waiting.done()

        gate.release.set()
        await removing

        with pytest.raises(StaleTransferError):
            await waiting

    async def test_a_wait_that_starts_during_a_removal_waits_for_it(self, rig: Rig):
        record = await rig.download()
        gate = Gate(rig)
        removing = asyncio.ensure_future(rig.transfers.runtime.remove(record))
        await until_reached(gate.reached, removing)
        assert record.state is S.ABORTED

        waiting = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()
        assert not waiting.done()

        gate.release.set()
        await removing

        with pytest.raises(StaleTransferError):
            await waiting

    async def test_waiters_of_a_removal_that_fails_get_the_transfer_as_it_is(self, rig: Rig):
        record = await rig.download()
        gate = Gate(rig, fail=OSError(5, 'disk'))
        before = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()
        removing = asyncio.ensure_future(rig.transfers.runtime.remove(record))
        await until_reached(gate.reached, removing)
        after = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()
        assert not before.done() and not after.done()

        gate.release.set()
        with pytest.raises(OSError, match='disk'):
            await removing

        assert (await before).state is S.ABORTED
        assert (await after).state is S.ABORTED
        assert not record.removed

    async def test_removals_at_the_same_time_leave_nothing_behind(self, rig: Rig):
        record = await rig.download()
        gate = Gate(rig)
        removals = [asyncio.ensure_future(rig.transfers.runtime.remove(record)) for _ in range(2)]
        await until_reached(gate.reached, removals[0])
        waiting = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()

        gate.release.set()
        await asyncio.gather(*removals)

        with pytest.raises(StaleTransferError):
            await waiting
        assert not rig.transfers.runtime._removing
        assert rig.transfers.runtime._waiting == {}

    async def test_a_terminal_state_that_came_first_beats_a_stop(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        waiting = asyncio.ensure_future(rig.transfers.runtime.wait(record))
        await let_the_loop_run()

        await rig.transfers.runtime.abort(record)
        await rig.transfers.stop()

        assert (await waiting).state is S.ABORTED


class TestAbsoluteDestinationWithoutADownloadDirectory:
    async def test_the_file_is_received_next_to_where_it_goes_and_put_there(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig = Rig(tmp_path, clock, scope)
        rig.config = TransferConfig()
        destination = tmp_path / 'music'
        try:
            record = await rig.transfers.placement.download('alice', REMOTE, directory=destination)
            snapshot = rig.transfers.service.snapshot(record)
            assert snapshot.destination == destination / 'track.flac'

            service = rig.transfers.service
            rig.transfers.runtime.workflow(record).move(record, S.CONNECTING)
            rig.transfers.runtime.workflow(record).move(record, S.TRANSFERRING)
            writer = await rig.storage.open_partial(snapshot, len(DATA), resume=False)  # type: ignore[attr-defined]
            await writer.write(DATA)
            await writer.close()
            service.set_size(record, len(DATA))
            service.set_partial(record, writer.incomplete_path, len(DATA), len(DATA))
            assert (
                record.data.incomplete_path is not None
                and record.data.incomplete_path.parent == destination / '.incomplete'
            )

            await rig.transfers.runtime.downloads.finalise(record)

            assert record.state is S.COMPLETE
            assert (destination / 'track.flac').read_bytes() == DATA
        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def test_an_explicit_incomplete_directory_is_used_first(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig = Rig(tmp_path, clock, scope)
        rig.config = TransferConfig(
            download=DownloadConfig(incomplete_directory=tmp_path / 'partial', min_free_space=0)
        )
        try:
            record = await rig.transfers.placement.download('alice', REMOTE, directory=tmp_path / 'music')
            writer = await rig.storage.open_partial(  # type: ignore[attr-defined]
                rig.transfers.service.snapshot(record), len(DATA), resume=False
            )
            await writer.close()

            assert writer.incomplete_path is not None and writer.incomplete_path.parent == tmp_path / 'partial'
        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def test_a_relative_directory_still_needs_the_download_directory(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig = Rig(tmp_path, clock, scope)
        rig.config = TransferConfig()
        try:
            with pytest.raises(ValueError, match='download directory'):
                await rig.transfers.placement.download('alice', REMOTE, directory='albums')
        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def test_what_an_abort_leaves_there_is_found_by_the_next_start(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope
    ):
        rig = Rig(tmp_path, clock, scope)
        rig.config = TransferConfig()
        destination = tmp_path / 'music'
        record = await rig.transfers.placement.download('alice', REMOTE, directory=destination)
        snapshot = rig.transfers.service.snapshot(record)
        writer = await rig.storage.open_partial(snapshot, len(DATA), resume=False)  # type: ignore[attr-defined]
        await writer.write(DATA)
        await writer.close()
        rig.transfers.service.set_partial(record, writer.incomplete_path, 10, 10)
        await rig.transfers.service.save_durable(record)
        rig.transfers.runtime.workflow(record).move(record, S.ABORTED)  # the abort stopped before it deleted anything
        partial = writer.incomplete_path
        assert partial is not None and partial.exists()

        again = Rig(tmp_path, clock, scope, store=rig.store)
        again.config = rig.config
        await again.transfers.start()

        assert not partial.exists()
        await again.transfers.stop()
        await again.storage.close()  # type: ignore[attr-defined]
        await rig.transfers.stop()
        await rig.storage.close()  # type: ignore[attr-defined]


def failure(reason: TransferFailure = TransferFailure.LOCAL_IO_ERROR) -> FailureInfo:
    return FailureInfo(reason, None, 'it failed')


class TestRestart:
    async def test_a_complete_download_starts_over_and_keeps_its_file(self, rig: Rig):
        record = await rig.download()
        await rig.transfers.runtime.downloads.finalise(record)

        await rig.transfers.runtime.downloads.restart(record)

        assert record.state is S.QUEUED
        assert (record.data.size, record.data.local_path, record.activity.bytes_transferred) == (None, None, 0)
        assert rig.target.read_bytes() == DATA

    async def test_a_failed_download_loses_what_it_received(self, rig: Rig):
        record = await rig.download()
        partial = record.data.incomplete_path
        assert partial is not None and partial.exists()
        rig.transfers.runtime.workflow(record).move(record, S.FAILED, failure())

        await rig.transfers.runtime.downloads.restart(record)

        assert not partial.exists()
        assert (record.state, record.data.partial_size, record.data.incomplete_path) == (S.QUEUED, None, None)
        assert record.data.failure is None
        row = rig.store.rows[record.id]
        assert (row.state, row.partial_size, row.incomplete_path, row.failure) == (S.QUEUED, None, None, None)

    async def test_an_aborted_download_starts_over(self, rig: Rig):
        record = await rig.download()
        await rig.transfers.runtime.abort(record)

        await rig.transfers.runtime.downloads.restart(record)

        assert record.state is S.QUEUED

    async def test_the_destination_that_was_chosen_stays(self, rig: Rig):
        record = await rig.transfers.placement.download('alice', REMOTE, directory='albums', filename='x.flac')
        await rig.transfers.runtime.abort(record)

        await rig.transfers.runtime.downloads.restart(record)

        assert (record.data.directory_override, record.data.filename_override) == ('albums', 'x.flac')

    @pytest.mark.parametrize('state', [S.QUEUED, S.CONNECTING, S.TRANSFERRING, S.PAUSED])
    async def test_what_is_not_over_is_refused(self, rig: Rig, state: TransferState):
        record = await rig.download(S.QUEUED if state is S.PAUSED else state)
        if state is S.PAUSED:
            await rig.transfers.runtime.pause(record)
        partial = record.data.incomplete_path

        with pytest.raises(InvalidTransition):
            await rig.transfers.runtime.downloads.restart(record)

        assert record.state is state
        assert partial is not None and partial.exists()

    async def test_data_that_cannot_be_deleted_leaves_the_download_as_it_is(self, rig: Rig):
        record = await rig.download()
        rig.transfers.runtime.workflow(record).move(record, S.FAILED, failure())
        rig.ops.fail('unlink', PermissionError(13, 'denied'))

        with pytest.raises(PermissionError):
            await rig.transfers.runtime.downloads.restart(record)
        assert record.state is S.FAILED
        assert record.data.incomplete_path is not None

        await rig.transfers.runtime.downloads.restart(record)

        assert record.state is S.QUEUED

    async def test_a_restart_and_a_remove_together(self, rig: Rig):
        record = await rig.download()
        await rig.transfers.runtime.abort(record)

        results = await asyncio.gather(
            rig.transfers.runtime.remove(record),
            rig.transfers.runtime.downloads.restart(record),
            return_exceptions=True,
        )

        assert record.removed
        assert results[0] is None and isinstance(results[1], StaleTransferError)


class TestResumeAfterTheMove:
    """The file got its name, and a failure came before that was stored"""

    @pytest.mark.parametrize('across', [False, True])
    async def test_nothing_is_left_behind(self, tmp_path: Path, clock: ManualClock, scope: TaskScope, across: bool):
        rig = Rig(tmp_path, clock, scope, use_links=False)
        if across:
            rig.ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]

        try:
            record = await rig.download()
            rig.ops.fail('fsync_dir', OSError(errno.EIO, 'sync'))
            with pytest.raises(OSError, match='sync'):
                await rig.transfers.runtime.downloads.finalise(record)

            rig.transfers.runtime.workflow(record).move(record, S.PAUSED)

            await rig.transfers.runtime.downloads.resume(record)

            assert (record.state, record.data.local_path) == (S.COMPLETE, rig.target)
            assert record.activity.version == rig.ops.stamp(rig.target)
            assert rig.target.read_bytes() == DATA
            assert list((tmp_path / 'downloads' / '.incomplete').iterdir()) == []
        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def test_a_clean_up_that_fails_does_not_stop_it(self, tmp_path: Path, clock: ManualClock, scope: TaskScope):
        rig = Rig(tmp_path, clock, scope, use_links=False)
        try:
            record = await rig.download()
            rig.ops.fail('fsync_dir', OSError(errno.EIO, 'sync'))
            with pytest.raises(OSError, match='sync'):
                await rig.transfers.runtime.downloads.finalise(record)

            rig.transfers.runtime.workflow(record).move(record, S.PAUSED)
            rig.ops.fail('unlink', OSError(errno.EIO, 'the disk'))

            await rig.transfers.runtime.downloads.resume(record)

            assert (record.state, record.data.local_path) == (S.COMPLETE, rig.target)
            assert record.data.finalisation is None
        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]


class TestSetDestination:
    @pytest.mark.parametrize('state', [S.QUEUED, S.CONNECTING, S.TRANSFERRING])
    async def test_the_file_goes_to_the_new_place(self, rig: Rig, state: TransferState):
        record = await rig.download(state)

        await rig.transfers.placement.set_destination(record, directory='albums', filename='x.flac')
        await rig.transfers.runtime.downloads.finalise(record)

        expected = rig.root / 'downloads' / 'albums' / 'x.flac'
        assert record.data.local_path == expected
        assert expected.read_bytes() == DATA

    async def test_it_is_stored_and_what_is_left_out_stays(self, rig: Rig):
        record = await rig.transfers.placement.download('alice', REMOTE, directory='albums', filename='x.flac')

        await rig.transfers.placement.set_destination(record, directory='other')
        assert rig.transfers.service.snapshot(record).destination == rig.root / 'downloads' / 'other' / 'x.flac'
        await rig.transfers.placement.set_destination(record, filename='y.flac')

        assert rig.transfers.service.snapshot(record).destination == rig.root / 'downloads' / 'other' / 'y.flac'
        row = rig.store.rows[record.id]
        assert (row.directory_override, row.filename_override) == ('other', 'y.flac')

    async def test_a_complete_download_is_refused(self, rig: Rig):
        record = await rig.download()
        await rig.transfers.runtime.downloads.finalise(record)

        with pytest.raises(InvalidTransition, match='in its place'):
            await rig.transfers.placement.set_destination(record, directory='albums')

        assert record.data.directory_override is None

    async def test_a_directory_that_leaves_the_download_directory_is_refused(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)

        with pytest.raises(UnsafeDownloadPathError):
            await rig.transfers.placement.set_destination(record, directory='../x')

        assert record.data.directory_override is None

    async def test_a_relative_directory_needs_a_download_directory(self, rig: Rig):
        record = await rig.download(S.QUEUED, data=None)
        rig.config = TransferConfig()

        with pytest.raises(ValueError, match='download directory'):
            await rig.transfers.placement.set_destination(record, directory='albums')

        await rig.transfers.placement.set_destination(record, directory=rig.root / 'absolute')
        assert record.data.directory_override == str(rig.root / 'absolute')

    @pytest.mark.parametrize('use_links', [True, False])
    async def test_a_place_that_could_not_be_written_to_is_replaced(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope, use_links: bool
    ):
        """What it is for: the file did not fit where it had to go"""
        rig = Rig(tmp_path, clock, scope, use_links=use_links)
        try:
            record = await rig.download()
            rig.ops.fail('link' if use_links else 'replace', OSError(5, 'no'))
            with pytest.raises(OSError):
                await rig.transfers.runtime.downloads.finalise(record)
            rig.transfers.runtime.workflow(record).move(record, S.FAILED, failure())

            await rig.transfers.placement.set_destination(record, directory='albums')
            await rig.transfers.runtime.downloads.finisher.complete_locked(record, resuming=True, recovering=True)

            expected = rig.root / 'downloads' / 'albums' / 'track.flac'
            assert record.data.local_path == expected
            assert expected.read_bytes() == DATA
            assert not rig.target.exists()

        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    @pytest.mark.parametrize('across', [False, True])
    @pytest.mark.parametrize('use_links', [True, False])
    async def test_a_file_that_got_there_after_all_completes_the_download(
        self, tmp_path: Path, clock: ManualClock, scope: TaskScope, use_links: bool, across: bool
    ):
        rig = Rig(tmp_path, clock, scope, use_links=use_links)
        if across:
            rig.ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]
        try:
            record = await rig.download()
            rig.ops.fail('fsync_dir', OSError(5, 'sync'))
            with pytest.raises(OSError, match='sync'):
                await rig.transfers.runtime.downloads.finalise(record)
            rig.transfers.runtime.workflow(record).move(record, S.FAILED, failure())

            with pytest.raises(InvalidTransition):
                await rig.transfers.placement.set_destination(record, directory='albums')

            assert (record.state, record.data.local_path) == (S.COMPLETE, rig.target)
            assert rig.target.read_bytes() == DATA
            assert not (rig.target.parent / 'albums').exists()
            assert [path.name for path in rig.target.parent.iterdir() if path.is_file()] == ['track.flac']

        finally:
            await rig.transfers.stop()
            await rig.storage.close()  # type: ignore[attr-defined]

    async def failed(self, rig: Rig, operation: str) -> TransferRecord:
        """A download whose finalisation failed at one operation of the disk"""
        record = await rig.download()
        rig.ops.fail(operation, OSError(5, 'the disk'))
        with pytest.raises(OSError, match='the disk'):
            await rig.transfers.runtime.downloads.finalise(record)
        rig.transfers.runtime.workflow(record).move(record, S.FAILED, failure())
        return record

    async def test_the_only_copy_of_the_data_is_not_removed(self, rig: Rig):
        rig.ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]
        record = await self.failed(rig, 'link')
        assert record.data.incomplete_path is not None
        record.data.incomplete_path.unlink()

        with pytest.raises(OSError, match='all there is'):
            await rig.transfers.placement.set_destination(record, directory='albums')

        assert record.data.directory_override is None
        await rig.transfers.runtime.downloads.resume(record)
        assert (record.state, record.data.local_path) == (S.COMPLETE, rig.target)
        assert rig.target.read_bytes() == DATA

    async def test_the_place_that_it_has_already_leaves_a_finalisation_alone(self, rig: Rig):
        record = await self.failed(rig, 'fsync_dir')

        await rig.transfers.placement.set_destination(record)
        assert record.state is S.FAILED and record.data.finalisation is not None

        await rig.transfers.runtime.downloads.resume(record)
        assert (record.state, record.data.local_path) == (S.COMPLETE, rig.target)

    @pytest.mark.parametrize('operation', ['abort', 'restart', 'remove'])
    async def test_a_file_that_nobody_was_told_of_goes_with_the_rest(self, rig: Rig, operation: str):
        record = await self.failed(rig, 'fsync_dir')
        assert rig.target.exists()

        runtime = rig.transfers.runtime
        commands = {'abort': runtime.abort, 'restart': runtime.downloads.restart, 'remove': runtime.remove}
        await commands[operation](record)

        assert not rig.target.exists()

    async def test_a_name_that_somebody_else_took_meanwhile_stays_theirs(self, rig: Rig):
        record = await self.failed(rig, 'fsync_dir')
        rig.target.unlink()
        rig.target.write_bytes(DATA)

        await rig.transfers.placement.set_destination(record, directory='albums')
        await rig.transfers.runtime.abort(record)

        assert rig.target.read_bytes() == DATA
