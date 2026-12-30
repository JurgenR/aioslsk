"""Reading a download, whatever happens to it meanwhile"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
import errno
import os
from pathlib import Path
import sys
import threading
from typing import Any

import pytest
import pytest_asyncio

from aioslsk._api.readers import DownloadReader
from aioslsk._core.storage.memory import MemoryDownloadStorage
from aioslsk._core.transfers.readers import READ_LIMIT, WORTH_WAITING, WORTH_WAKING
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._model.enums import OnExists, TransferFailure, TransferState
from aioslsk._model.errors import (
    ClientStoppedError,
    DownloadRestartedError,
    StoreError,
    TransferAbortedError,
    TransferFailedError,
    TransferRemovedError,
)
from aioslsk._model.storage import PartialWriter, StoredBytes
from aioslsk._model.transfers import FailureInfo
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.test_component import REMOTE, Rig
from tests.waiting import eventually, let_the_loop_run, until_reached

S = TransferState
DATA = bytes((i * 31 + i // 251) % 256 for i in range(200_000))
SIZE = len(DATA)


class Download:
    """A download whose bytes come when the test says so"""

    def __init__(self, rig: Rig, record: TransferRecord) -> None:
        self.rig = rig
        self.record = record
        self.writer: PartialWriter | None = None

    @property
    def service(self) -> Any:
        return self.rig.transfers.service

    def reader(self) -> DownloadReader:
        return DownloadReader(self.rig.transfers.open_reader(self.record))

    def move(self, state: TransferState, failure: FailureInfo | None = None) -> None:
        self.rig.transfers.controller._move(self.record, state, failure)

    async def begin(self, size: int = SIZE, *, resume: bool = False) -> None:
        self.move(S.CONNECTING)
        self.service.set_size(self.record, size)
        self.writer = await self.rig.storage.open_partial(  # type: ignore[attr-defined]
            self.service.snapshot(self.record), size, resume=resume
        )
        self.service.set_partial(self.record, self.writer.incomplete_path, size, self.writer.offset)
        await self.service.save_durable(self.record)
        self.move(S.TRANSFERRING)

    async def receive(self, data: bytes) -> None:
        assert self.writer is not None
        await self.writer.write(data)
        self.service.add_progress(self.record, len(data))

    async def end(self, state: TransferState, failure: FailureInfo | None = None) -> None:
        assert self.writer is not None
        await self.writer.close()
        self.move(state, failure)

    async def finish(self) -> None:
        assert self.writer is not None
        await self.writer.close()
        await self.rig.transfers.controller.finalise(self.record)


@pytest_asyncio.fixture(params=['files', 'memory'])
async def rig(request: pytest.FixtureRequest, tmp_path: Path, clock: ManualClock, scope: TaskScope):
    storage = MemoryDownloadStorage() if request.param == 'memory' else None
    rig = Rig(tmp_path, clock, scope, storage=storage)
    yield rig
    await rig.transfers.stop()
    assert len(rig.transfers.readers) == 0
    if storage is None:
        assert not rig.storage._turns  # type: ignore[attr-defined]
        await rig.storage.close()  # type: ignore[attr-defined]


@pytest_asyncio.fixture
async def files(tmp_path: Path, clock: ManualClock, scope: TaskScope):
    rig = Rig(tmp_path, clock, scope)
    yield rig
    await rig.transfers.stop()
    await rig.storage.close()  # type: ignore[attr-defined]


@pytest_asyncio.fixture
async def download(rig: Rig) -> Download:
    return Download(rig, await rig.transfers.download('alice', REMOTE))


@pytest.fixture
def start(scope: TaskScope) -> Callable[[Awaitable[Any]], asyncio.Task[Any]]:
    """Run something that is going to wait, and give what came of it: a task
    of the scope must not end with an error
    """

    async def outcome(awaitable: Awaitable[Any]) -> Any:
        try:
            return await awaitable
        except Exception as exc:
            return exc

    return lambda awaitable: scope.spawn(outcome(awaitable), name='reader')


async def waits(rig: Rig, task: asyncio.Task[Any]) -> None:
    """The reader got to where it waits, and does not go on by itself"""
    await eventually(lambda: len(rig.transfers.readers) or task.done())
    await let_the_loop_run(50)
    assert not task.done()


def forget_what_is_known(record: TransferRecord) -> None:
    """As after a start of the client"""
    record.activity.bytes_transferred = 0
    record.activity.counted = False


def move_to_another_number(source: Path, target: Path) -> None:
    """A move that leaves everything but the number of the file"""
    if target.exists():
        raise FileExistsError(errno.EEXIST, 'exists', str(target))

    written = source.stat().st_mtime_ns
    target.write_bytes(source.read_bytes())
    os.utime(target, ns=(written, written))
    source.unlink()


async def rest(reader: DownloadReader) -> bytes:
    chunks = []
    while chunk := await reader.read():
        chunks.append(chunk)

    return b''.join(chunks)


class TestWaiting:
    async def test_the_size_is_waited_for(self, rig: Rig, download: Download, start: Any):
        reader = download.reader()
        task = start(reader.wait_size())
        await waits(rig, task)
        assert (reader.size, reader.available) == (None, 0)

        await download.begin()

        assert await task == reader.size == SIZE
        await download.end(S.PAUSED)

    async def test_bytes_are_waited_for_through_everything(self, rig: Rig, download: Download, start: Any):
        """In the queue, while connecting, in a pause and after a retry"""
        task = start(rest(download.reader()))
        await waits(rig, task)

        await download.begin()
        await waits(rig, task)
        await download.receive(DATA[:70_000])
        await download.end(S.PAUSED)
        await waits(rig, task)
        download.move(S.QUEUED)
        await waits(rig, task)
        await download.begin(resume=True)
        await download.receive(DATA[70_000:])
        await download.finish()

        assert await task == DATA

    async def test_the_end_is_there_before_the_file_is_in_its_place(self, download: Download):
        await download.begin()
        await download.receive(DATA)

        assert await rest(download.reader()) == DATA
        assert download.record.state is S.TRANSFERRING
        await download.end(S.PAUSED)

    async def test_a_few_bytes_are_given_after_a_moment(
        self, rig: Rig, download: Download, start: Any, clock: ManualClock
    ):
        await download.begin()
        task = start(download.reader().read())
        await waits(rig, task)
        await download.receive(DATA[:10])
        await waits(rig, task)

        await clock.advance(WORTH_WAITING)

        assert await task == DATA[:10]
        await download.end(S.PAUSED)

    async def test_enough_bytes_are_given_at_once(self, rig: Rig, download: Download, start: Any):
        await download.begin()
        task = start(download.reader().read())
        await download.receive(DATA[:10])
        await waits(rig, task)

        await download.receive(DATA[10:WORTH_WAKING])

        assert await task == DATA[:WORTH_WAKING]
        await download.end(S.PAUSED)

    async def test_a_pause_does_not_hold_back_the_few_bytes(self, rig: Rig, download: Download, start: Any):
        await download.begin()
        task = start(download.reader().read())
        await download.receive(DATA[:10])
        await waits(rig, task)

        await download.end(S.PAUSED)

        assert await task == DATA[:10]

    async def test_a_reader_that_leaves_has_read_nothing(self, rig: Rig, download: Download, scope: TaskScope):
        await download.begin()
        reader = download.reader()
        task = scope.spawn(reader.read(), name='reader')
        await waits(rig, task)

        task.cancel()
        await asyncio.wait([task])

        assert len(rig.transfers.readers) == 0
        await download.receive(DATA)
        assert await reader.read(100) == DATA[:100]
        await download.end(S.PAUSED)

    async def test_a_reader_is_not_woken_for_bytes_before_its_position(self, rig: Rig, download: Download, start: Any):
        await download.begin()
        reader = download.reader()
        reader.seek(1000)
        task = start(reader.read())
        await waits(rig, task)
        [waiter] = rig.transfers.readers._waiting[download.record.id]

        await download.receive(DATA[:1000])
        assert not waiter.woken.done()

        await download.receive(DATA[1000:])
        assert waiter.woken.done()
        assert await task == DATA[1000 : 1000 + WORTH_WAKING]
        await download.end(S.PAUSED)

    async def test_readers_do_not_share_a_position(self, download: Download):
        await download.begin()
        await download.receive(DATA)
        one, two = download.reader(), download.reader()
        two.seek(1000)

        assert await one.read(10) == DATA[:10]
        assert await two.read(10) == DATA[1000:1010]
        assert (one.tell(), two.tell()) == (10, 1010)
        await download.end(S.PAUSED)


class TestPosition:
    async def test_a_position_that_is_not_there_yet_is_waited_for(self, rig: Rig, download: Download, start: Any):
        await download.begin()
        await download.receive(DATA[:100_000])
        reader = download.reader()
        reader.seek(150_000)
        task = start(reader.read(10))
        await waits(rig, task)

        await download.receive(DATA[100_000:])

        assert await task == DATA[150_000:150_010]
        await download.end(S.PAUSED)

    @pytest.mark.parametrize('position', [SIZE, SIZE + 1, SIZE * 2])
    async def test_at_and_past_the_end_there_is_nothing(self, download: Download, position: int):
        await download.begin()
        await download.receive(DATA)
        reader = download.reader()
        reader.seek(position)

        assert await reader.read() == b''
        assert reader.tell() == position
        await download.end(S.PAUSED)

    async def test_the_end_of_a_file_that_is_not_all_there_is_waited_for(
        self, rig: Rig, download: Download, start: Any
    ):
        await download.begin()
        await download.receive(DATA[:1000])
        reader = download.reader()
        reader.seek(SIZE)
        task = start(reader.read())
        await waits(rig, task)

        await download.receive(DATA[1000:])

        assert await task == b''
        await download.end(S.PAUSED)

    async def test_an_empty_file(self, download: Download):
        await download.begin(0)

        assert await download.reader().read() == b''
        await download.end(S.PAUSED)

    async def test_one_read_has_a_limit(self, download: Download):
        size = READ_LIMIT + 10
        await download.begin(size)
        await download.receive(bytes(size))

        assert len(await download.reader().read(size)) == READ_LIMIT
        await download.end(S.PAUSED)

    async def test_what_makes_no_sense_is_refused(self, download: Download):
        reader = download.reader()
        with pytest.raises(ValueError):
            reader.seek(-1)

        with pytest.raises(ValueError):
            await reader.read(0)

        await reader.close()
        await reader.close()
        for call in (reader.read, reader.wait_size):
            with pytest.raises(ValueError, match='closed'):
                await call()

        with pytest.raises(ValueError, match='closed'):
            reader.seek(0)

    async def test_two_tasks_cannot_read_together(self, rig: Rig, download: Download, start: Any):
        reader = download.reader()
        task = start(reader.read())
        await waits(rig, task)

        with pytest.raises(RuntimeError):
            await reader.read()

        await rig.transfers.stop()
        assert isinstance(await task, ClientStoppedError)


class TestEndings:
    async def test_a_failure_gives_what_there_is_first(self, rig: Rig, download: Download, start: Any):
        await download.begin()
        await download.receive(DATA[:1000])
        failure = FailureInfo(TransferFailure.FILE_NOT_SHARED)
        await download.end(S.FAILED, failure)
        reader = download.reader()

        assert await reader.read() == DATA[:1000]
        with pytest.raises(TransferFailedError) as caught:
            await reader.read()

        assert caught.value.failure == failure
        # The same reader goes on when the download does
        download.move(S.QUEUED)
        task = start(rest(reader))
        await waits(rig, task)
        await download.begin(resume=True)
        await download.receive(DATA[1000:])
        assert await task == DATA[1000:]
        await download.end(S.PAUSED)

    async def test_a_failure_wakes_who_waits_for_the_size(self, rig: Rig, download: Download, start: Any):
        task = start(download.reader().wait_size())
        await waits(rig, task)

        download.move(S.FAILED, FailureInfo(TransferFailure.FILE_NOT_SHARED))

        assert isinstance(await task, TransferFailedError)

    @pytest.mark.parametrize('call', ['read', 'wait_size'])
    @pytest.mark.parametrize(
        ('operation', 'error'), [('abort', TransferAbortedError), ('remove', TransferRemovedError)]
    )
    async def test_an_abort_and_a_removal(
        self, rig: Rig, download: Download, start: Any, operation: str, error: type[Exception], call: str
    ):
        reader = download.reader()
        task = start(getattr(reader, call)())
        await waits(rig, task)

        await getattr(rig.transfers.controller, operation)(download.record)

        assert type(await task) is error
        with pytest.raises(error):
            await getattr(reader, call)()

    async def test_a_removal_is_not_told_as_an_abort(self, files: Rig, start: Any, monkeypatch: Any):
        """The transfer is aborted first, and is there until its data is gone"""
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA[:10])
        await download.end(S.PAUSED)
        reader = download.reader()
        reader.seek(10)
        task = start(reader.read())
        await waits(files, task)
        reached, release = asyncio.Event(), asyncio.Event()
        discard = files.storage.discard  # type: ignore[attr-defined]

        async def held(*args: Any) -> None:
            reached.set()
            await release.wait()
            await discard(*args)

        monkeypatch.setattr(files.storage, 'discard', held)
        removing = start(files.transfers.controller.remove(download.record))
        await until_reached(reached, removing)
        await let_the_loop_run()
        state = download.record.state
        release.set()

        assert state is S.ABORTED
        assert type(await task) is TransferRemovedError
        assert await removing is None

    async def test_the_client_stops(self, rig: Rig, download: Download, start: Any):
        await download.begin()
        await download.receive(DATA[:1000])
        await download.end(S.PAUSED)
        reader = download.reader()
        reader.seek(1000)
        task = start(reader.read())
        await waits(rig, task)

        await rig.transfers.stop()

        assert isinstance(await task, ClientStoppedError)
        reader.seek(0)
        with pytest.raises(ClientStoppedError):
            await reader.read()

        with pytest.raises(ClientStoppedError):
            download.reader()


class TestStartedOver:
    @staticmethod
    async def assert_over(reader: DownloadReader) -> None:
        for call in (reader.read, reader.wait_size):
            with pytest.raises(DownloadRestartedError):
                await call()

    @pytest.mark.parametrize('state', [S.COMPLETE, S.FAILED])
    async def test_a_restart(self, rig: Rig, download: Download, start: Any, state: TransferState):
        await download.begin()
        if state is S.COMPLETE:
            await download.receive(DATA)
            await download.finish()
        else:
            await download.receive(DATA[:1000])
            await download.end(state, FailureInfo(TransferFailure.FILE_NOT_SHARED))

        used, unused = download.reader(), download.reader()
        await used.read(10)

        await rig.transfers.controller.restart(download.record)

        await self.assert_over(used)
        # It was given nothing, so nothing that it was given is wrong
        task = start(rest(unused))
        await waits(rig, task)
        await download.begin()
        await download.receive(DATA[::-1])
        assert await task == DATA[::-1]
        await download.end(S.PAUSED)

    async def test_a_restart_during_a_read(self, rig: Rig, download: Download, start: Any, monkeypatch: Any):
        """What was read is of the old data, and the new download has failed
        as well by the time that it is there
        """
        failure = FailureInfo(TransferFailure.FILE_NOT_SHARED)
        await download.begin()
        await download.receive(DATA[:1000])
        await download.end(S.FAILED, failure)
        reached, release = asyncio.Event(), asyncio.Event()
        read = rig.storage.read_at  # type: ignore[attr-defined]

        async def held(*args: Any) -> StoredBytes:
            data = await read(*args)
            reached.set()
            await release.wait()
            return data

        monkeypatch.setattr(rig.storage, 'read_at', held)
        task = start(download.reader().read(10))
        await until_reached(reached, task)
        await rig.transfers.controller.restart(download.record)
        await download.begin()
        await download.receive(DATA[1000:2000])
        await download.end(S.FAILED, failure)
        release.set()

        assert await task == DATA[1000:1010]

    async def test_another_size(self, rig: Rig, download: Download):
        await download.begin()
        await download.receive(DATA[:1000])
        await download.end(S.QUEUED)
        reader, new = download.reader(), download.reader()
        await reader.read()

        await download.begin(SIZE - 1)

        await self.assert_over(reader)
        assert (await new.wait_size(), new.available) == (SIZE - 1, 0)
        await download.end(S.PAUSED)

    async def test_the_old_bytes_do_not_count_for_the_new_size(self, download: Download):
        await download.begin()
        await download.receive(DATA[:1000])
        await download.end(S.QUEUED)
        download.move(S.CONNECTING)

        download.service.set_size(download.record, SIZE + 1)

        assert download.reader().available == 0

    async def test_a_size_that_was_asked_counts_as_read(self, download: Download):
        await download.begin()
        reader = download.reader()
        await reader.wait_size()
        await download.end(S.QUEUED)

        await download.begin(SIZE - 1)

        await self.assert_over(reader)
        await download.end(S.PAUSED)

    async def test_what_was_received_is_gone(self, download: Download):
        await download.begin()
        await download.receive(DATA[:1000])
        reader = download.reader()
        await reader.read(1000)
        await download.end(S.QUEUED)

        await download.begin(resume=False)

        await self.assert_over(reader)
        await download.end(S.PAUSED)

    async def test_a_file_that_was_there_took_its_place(self, files: Rig):
        """What was received of the other one is not a part of it"""
        config = replace(files.config.download, skip_existing=True)
        files.config = replace(files.config, download=config)
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA[:1000])
        await download.end(S.QUEUED)
        files.target.write_bytes(DATA[::-1])
        reader, new = download.reader(), download.reader()
        await reader.read(10)
        download.move(S.CONNECTING)

        async with download.service.lock(download.record):
            assert await files.transfers.controller.finisher.adopt_existing_locked(download.record, SIZE)

        await self.assert_over(reader)
        assert await rest(new) == DATA[::-1]

    async def test_a_resume_is_not_a_new_beginning(self, download: Download):
        await download.begin()
        await download.receive(DATA[:1000])
        reader = download.reader()
        await reader.read(1000)
        await download.end(S.QUEUED)

        await download.begin(resume=True)
        await download.receive(DATA[1000:])

        assert await rest(reader) == DATA[1000:]
        await download.end(S.PAUSED)


class TestFinished:
    async def test_a_reader_goes_on_in_the_finished_file(self, rig: Rig, download: Download):
        await download.begin()
        await download.receive(DATA)
        reader = download.reader()
        first = await reader.read(1000)

        await download.finish()

        assert download.record.state is S.COMPLETE
        assert first + await rest(reader) == DATA
        assert (reader.size, reader.available) == (SIZE, SIZE)

    async def test_a_finished_file_that_is_gone(self, files: Rig):
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA)
        await download.finish()
        files.target.unlink()

        with pytest.raises(FileNotFoundError):
            await download.reader().read()

    async def test_a_finished_file_that_became_shorter(self, files: Rig):
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA)
        await download.finish()
        reader = download.reader()
        await reader.read(10)
        files.target.write_bytes(DATA[:10])

        for each in (reader, download.reader()):
            with pytest.raises(FileNotFoundError, match='one of 10 bytes'):
                await each.read()

    async def test_a_partial_file_that_is_gone_is_waited_for(self, files: Rig, start: Any):
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA)
        await download.end(S.PAUSED)
        path = download.record.data.incomplete_path
        assert path is not None
        path.unlink()
        task = start(download.reader().read())
        await waits(files, task)

        await files.transfers.controller.abort(download.record)

        assert isinstance(await task, TransferAbortedError)

    async def test_the_file_is_not_moved_while_it_is_read(self, files: Rig, start: Any, monkeypatch: Any):
        """Windows refuses that. The read is held in its thread"""
        files.storage._finaliser._platform = 'win32'  # type: ignore[attr-defined]
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA)
        reading, release = threading.Event(), threading.Event()
        read_at = files.ops.read_at
        order: list[str] = []

        def slow(path: Path, offset: int, size: int) -> Any:
            reading.set()
            assert release.wait(10)
            data = read_at(path, offset, size)
            order.append('read')
            return data

        rename = files.ops.rename

        def moving(source: Path, target: Path) -> None:
            order.append('move')
            rename(source, target)

        monkeypatch.setattr(files.ops, 'read_at', slow)
        monkeypatch.setattr(files.ops, 'rename', moving)
        task = start(download.reader().read(1000))
        await eventually(reading.is_set)
        finishing = start(download.finish())
        try:
            await eventually(lambda: files.storage._turns.users(download.record.id) == 2)  # type: ignore[attr-defined]
            await let_the_loop_run()
            assert order == []

        finally:
            release.set()

        assert await task == DATA[:1000]
        assert await finishing is None
        assert order == ['read', 'move']
        assert files.target.read_bytes() == DATA

    async def test_a_read_that_comes_during_the_move(self, files: Rig, start: Any, monkeypatch: Any):
        """It was asked for the partial file, which is gone once it is its
        turn, and is asked again for the finished one
        """
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA)
        reached, release = asyncio.Event(), asyncio.Event()
        complete = files.transfers.service.complete_download

        async def held(*args: Any, **kwargs: Any) -> None:
            reached.set()
            await release.wait()
            await complete(*args, **kwargs)

        monkeypatch.setattr(files.transfers.service, 'complete_download', held)
        finishing = start(download.finish())
        await until_reached(reached, finishing)
        task = start(download.reader().read(1000))
        await waits(files, task)

        release.set()

        assert await task == DATA[:1000]
        assert await finishing is None

    async def test_a_move_that_could_not_be_stored(self, files: Rig, start: Any, monkeypatch: Any):
        """The file has its name and the transfer is not complete: a reader
        waits for the next try, which finds the file where it is
        """
        download = Download(files, await files.transfers.download('alice', REMOTE))
        files.storage._finaliser._platform = 'win32'  # type: ignore[attr-defined]
        await download.begin()
        await download.receive(DATA)
        complete = files.transfers.service.complete_download

        def refused(*args: Any, **kwargs: Any) -> None:
            raise StoreError('the database')

        monkeypatch.setattr(files.transfers.service, 'complete_download', refused)
        with pytest.raises(OSError):
            await download.finish()

        assert files.target.exists()
        task = start(rest(download.reader()))
        await waits(files, task)

        monkeypatch.setattr(files.transfers.service, 'complete_download', complete)
        await files.transfers.controller.finalise(download.record)

        assert await task == DATA


class TestAfterAStart:
    async def test_what_is_on_disk_can_be_read(self, files: Rig, clock: ManualClock, scope: TaskScope):
        """Nothing is known of it before the storage was asked"""
        first = Download(files, await files.transfers.download('alice', REMOTE))
        await first.begin()
        await first.receive(DATA[:1000])
        await first.end(S.PAUSED)
        second = Download(files, first.record)
        forget_what_is_known(first.record)
        before = second.reader()
        assert before.available == 0

        async with second.reader() as reader:
            assert reader.available == 1000
            assert await reader.read() == DATA[:1000]

        assert await before.read() == DATA[:1000]

    async def test_a_resume_after_it_is_not_a_new_beginning(self, files: Rig):
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA[:1000])
        await download.end(S.PAUSED)
        forget_what_is_known(download.record)
        reader = download.reader()
        await reader.read()
        download.move(S.QUEUED)

        await download.begin(resume=True)
        await download.receive(DATA[1000:])

        assert await rest(reader) == DATA[1000:]
        await download.end(S.PAUSED)

    async def test_who_leaves_while_the_storage_is_asked(
        self, files: Rig, scope: TaskScope, monkeypatch: pytest.MonkeyPatch
    ):
        download, _, reached, release = await self.asked(files, monkeypatch)
        reader = download.reader()
        task = scope.spawn(reader.read(), name='reader')
        await until_reached(reached, task)

        task.cancel()
        await asyncio.wait([task])
        release.set()

        # The answer is not lost with who asked for it
        await eventually(lambda: download.reader().available == 1000)
        assert await reader.read() == DATA[:1000]

    @pytest.mark.parametrize('received', [0, 10])
    async def test_a_restart_while_the_storage_is_asked(
        self, files: Rig, start: Any, monkeypatch: pytest.MonkeyPatch, received: int
    ):
        """The answer is about data that is not there any more"""
        download, answers, reached, release = await self.asked(files, monkeypatch, S.FAILED)
        reader = download.reader()
        task = start(reader.read())
        await until_reached(reached, task)
        await files.transfers.controller.restart(download.record)
        await download.begin()
        await download.receive(DATA[:received])
        await download.end(S.PAUSED)

        release.set()
        await eventually(lambda: answers == [1000])
        await let_the_loop_run()

        assert reader.available == download.record.activity.bytes_transferred == received
        if received:
            assert await task == DATA[:10]
        else:
            await waits(files, task)
            await files.transfers.stop()
            assert isinstance(await task, ClientStoppedError)

    async def test_a_restart_that_received_nothing_yet(self, files: Rig, start: Any, monkeypatch: pytest.MonkeyPatch):
        download, answers, reached, release = await self.asked(files, monkeypatch, S.FAILED)
        task = start(download.reader().read())
        await until_reached(reached, task)
        await files.transfers.controller.restart(download.record)

        release.set()
        await eventually(lambda: answers == [1000])
        await let_the_loop_run()

        assert download.record.data.partial_size is None
        assert download.reader().available == 0
        await files.transfers.stop()
        assert isinstance(await task, ClientStoppedError)

    async def asked(
        self, files: Rig, monkeypatch: pytest.MonkeyPatch, state: TransferState = S.PAUSED
    ) -> tuple[Download, list[int], asyncio.Event, asyncio.Event]:
        """A download with 1000 bytes on disk that nobody knows of, and a
        storage that has looked and does not answer before ``release``
        """
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA[:1000])
        await download.end(state, FailureInfo(TransferFailure.FILE_NOT_SHARED) if state is S.FAILED else None)
        forget_what_is_known(download.record)
        reached, release = asyncio.Event(), asyncio.Event()
        answers: list[int] = []
        stored_size = files.storage.stored_size  # type: ignore[attr-defined]

        async def slow(snapshot: Any) -> int:
            size: int = await stored_size(snapshot)
            reached.set()
            await release.wait()
            answers.append(size)
            return size

        monkeypatch.setattr(files.storage, 'stored_size', slow)
        return download, answers, reached, release


class TestCountingAtTheStart:
    @staticmethod
    async def paused(rig: Rig) -> Download:
        download = Download(rig, await rig.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA[:1000])
        await download.end(S.PAUSED, None)
        forget_what_is_known(download.record)
        return download

    async def test_the_snapshot_tells_what_is_stored(self, files: Rig):
        download = await self.paused(files)

        await files.transfers.readers.count_all()

        assert files.transfers.service.snapshot(download.record).bytes_transferred == 1000

    async def test_a_storage_that_cannot_tell_does_not_stop_the_start(
        self, files: Rig, monkeypatch: pytest.MonkeyPatch
    ):
        download = await self.paused(files)

        async def denied(snapshot: Any) -> int:
            raise PermissionError("denied")

        with monkeypatch.context() as patch:
            patch.setattr(files.storage, 'stored_size', denied)
            await files.transfers.readers.count_all()

        assert files.transfers.service.snapshot(download.record).bytes_transferred == 0
        await files.transfers.readers.count(download.record)
        assert download.record.available == 1000


class TestAnotherFile:
    """The finished file is replaced while it is read"""

    @staticmethod
    async def finished(rig: Rig, username: str, data: bytes) -> Download:
        download = Download(rig, await rig.transfers.download(username, REMOTE))
        await download.begin()
        await download.receive(data)
        await download.finish()
        return download

    async def test_another_download_overwrites_it(self, files: Rig):
        config = replace(files.config.download, on_exists=OnExists.OVERWRITE)
        files.config = replace(files.config, download=config)
        alice = await self.finished(files, 'alice', DATA)
        one, two, unused = alice.reader(), alice.reader(), alice.reader()
        assert await one.read(1000) == await two.read(1000) == DATA[:1000]

        bob = await self.finished(files, 'bob', DATA[::-1])

        assert bob.record.data.local_path == alice.record.data.local_path
        for reader in (one, two):
            with pytest.raises(DownloadRestartedError):
                await reader.read(1000)

        assert await rest(unused) == await rest(bob.reader()) == DATA[::-1]

    async def test_it_is_overwritten_before_the_first_read_of_it(self, files: Rig):
        """The reader was given bytes of the partial file only"""
        config = replace(files.config.download, on_exists=OnExists.OVERWRITE)
        files.config = replace(files.config, download=config)
        alice = Download(files, await files.transfers.download('alice', REMOTE))
        await alice.begin()
        await alice.receive(DATA)
        reader = alice.reader()
        await reader.read(1000)
        await alice.finish()

        await self.finished(files, 'bob', DATA[::-1])

        with pytest.raises(DownloadRestartedError):
            await reader.read(1000)

    async def test_it_is_overwritten_before_it_is_complete(self, files: Rig, monkeypatch: pytest.MonkeyPatch):
        """After it got the name and before that was looked at again"""
        alice = Download(files, await files.transfers.download('alice', REMOTE))
        await alice.begin()
        await alice.receive(DATA)
        reader = alice.reader()
        await reader.read(1000)

        def overwritten(name: str) -> None:
            if name == 'after_link':
                other = files.root / 'other'
                other.write_bytes(DATA[::-1])
                other.replace(files.target)

        monkeypatch.setattr(files.ops, 'checkpoint', overwritten)
        await alice.finish()

        with pytest.raises(DownloadRestartedError):
            await reader.read(1000)

    @pytest.mark.parametrize('platform', ['linux', 'win32'])
    async def test_also_by_one_with_the_same_size_and_time(
        self, files: Rig, platform: str, monkeypatch: pytest.MonkeyPatch
    ):
        files.storage._finaliser._platform = platform  # type: ignore[attr-defined]
        alice = Download(files, await files.transfers.download('alice', REMOTE))
        await alice.begin()
        await alice.receive(DATA)
        reader = alice.reader()
        await reader.read(1000)

        def overwritten(name: str) -> None:
            if name in ('after_link', 'after_rename'):
                written = files.target.stat().st_mtime_ns
                other = files.root / 'other'
                other.write_bytes(DATA[::-1])
                os.utime(other, ns=(written, written))
                other.replace(files.target)

        monkeypatch.setattr(files.ops, 'checkpoint', overwritten)
        await alice.finish()

        assert files.target.read_bytes() == DATA[::-1]
        with pytest.raises(DownloadRestartedError):
            await reader.read(1000)

    async def test_it_is_overwritten_right_after_the_move(self, files: Rig, monkeypatch: pytest.MonkeyPatch):
        files.storage._finaliser._platform = 'win32'  # type: ignore[attr-defined]
        alice = Download(files, await files.transfers.download('alice', REMOTE))
        await alice.begin()
        await alice.receive(DATA)
        reader = alice.reader()
        await reader.read(1000)
        rename = files.ops.rename

        def overwritten(source: Path, target: Path) -> None:
            later = source.stat().st_mtime_ns + 10**9
            rename(source, target)
            other = files.root / 'other'
            other.write_bytes(DATA[::-1])
            os.utime(other, ns=(later, later))
            other.replace(target)

        monkeypatch.setattr(files.ops, 'rename', overwritten)
        await alice.finish()

        with pytest.raises(DownloadRestartedError):
            await reader.read(1000)

    @pytest.mark.parametrize('read_between', [False, True])
    @pytest.mark.parametrize('platform', ['linux', 'win32'])
    async def test_it_is_overwritten_after_a_recovery(self, files: Rig, platform: str, read_between: bool):
        """The try that moved the file did not get to the end, a later one
        found it in its place
        """
        config = replace(files.config.download, on_exists=OnExists.OVERWRITE)
        files.storage._finaliser._platform = platform  # type: ignore[attr-defined]
        alice = Download(files, await files.transfers.download('alice', REMOTE))
        await alice.begin()
        await alice.receive(DATA)
        reader = alice.reader()
        await reader.read(1000)
        files.ops.fail('fsync_dir', OSError(errno.EIO, 'sync'))
        with pytest.raises(OSError, match='sync'):
            await alice.finish()

        alice.move(S.QUEUED)
        async with alice.service.lock(alice.record):
            await files.transfers.controller.finisher.settle_locked(alice.record)

        assert alice.record.state is S.COMPLETE
        if read_between:
            assert await reader.read(1000) == DATA[1000:2000]

        files.config = replace(files.config, download=config)
        await self.finished(files, 'bob', DATA[::-1])

        with pytest.raises(DownloadRestartedError):
            await reader.read(1000)

    async def test_it_is_overwritten_after_it_was_found(self, files: Rig):
        """The file that was there already is a finished one like any other"""
        config = replace(files.config.download, skip_existing=True)
        files.config = replace(files.config, download=config)
        files.target.parent.mkdir(parents=True, exist_ok=True)
        files.target.write_bytes(DATA)
        download = Download(files, await files.transfers.download('alice', REMOTE))
        download.move(S.CONNECTING)
        async with download.service.lock(download.record):
            assert await files.transfers.controller.finisher.adopt_existing_locked(download.record, SIZE)

        version = files.ops.stamp(files.target)

        assert download.record.activity.version == version

    @pytest.mark.parametrize('data', [DATA + b'more!', DATA[:-5]])
    async def test_a_file_of_another_size_is_not_read(self, files: Rig, data: bytes):
        """Neither cut off nor to its end"""
        config = replace(files.config.download, on_exists=OnExists.OVERWRITE)
        files.config = replace(files.config, download=config)
        alice = await self.finished(files, 'alice', DATA)
        reader = alice.reader()
        await reader.read(1000)
        bob = Download(files, await files.transfers.download('bob', REMOTE))
        await bob.begin(len(data))
        await bob.receive(data)
        await bob.finish()

        for each in (reader, alice.reader()):
            with pytest.raises(FileNotFoundError, match='the finished file is gone'):
                await each.read(1000)

        assert await alice.reader().wait_size() == alice.reader().size == SIZE
        assert await rest(bob.reader()) == data

    @pytest.mark.parametrize('times', [1, 2, 3])
    async def test_it_is_written_to_during_a_read(self, files: Rig, times: int, monkeypatch: pytest.MonkeyPatch):
        """What was read is of neither the old nor the new file"""
        download = await self.finished(files, 'alice', DATA)
        used, unused = download.reader(), download.reader()
        await used.read(1000)
        written = files.target.stat().st_mtime_ns
        read_at = files.ops.read_at
        left = times

        def changing(path: Path, offset: int, size: int) -> Any:
            nonlocal left, written
            data, before, after = read_at(path, offset, size)
            if left:
                left -= 1
                written += 10**9
                files.target.write_bytes(DATA[::-1])
                os.utime(files.target, ns=(written, written))
                after = files.ops.stamp(path)

            return data, before, after

        monkeypatch.setattr(files.ops, 'read_at', changing)
        if times == 3:
            with pytest.raises(OSError, match='being written to'):
                await unused.read(1000)
        else:
            assert await unused.read(1000) == DATA[::-1][:1000]

        with pytest.raises(DownloadRestartedError):
            await used.read(1000)

    @pytest.mark.parametrize('how', ['replaced', 'written to'])
    async def test_somebody_else_changes_it(self, files: Rig, how: str):
        download = await self.finished(files, 'alice', DATA)
        reader = download.reader()
        await reader.read(1000)

        if how == 'replaced':
            other = files.root / 'other'
            other.write_bytes(DATA[::-1])
            other.replace(files.target)
        else:
            files.target.write_bytes(DATA[::-1])
            # The clock of a file system can be too coarse to tell the two writes apart
            later = files.target.stat().st_mtime_ns + 10**9
            os.utime(files.target, ns=(later, later))

        with pytest.raises(DownloadRestartedError):
            await reader.read(1000)

        assert await rest(download.reader()) == DATA[::-1]

    @pytest.mark.parametrize('platform', ['linux', 'win32'])
    async def test_a_file_that_takes_its_place_right_after_the_move(self, files: Rig, platform: str):
        """With the same size and time, so only its number tells"""
        files.storage._finaliser._platform = platform  # type: ignore[attr-defined]
        if platform == 'win32':
            files.ops.moves_open_files = False

        files.storage._finaliser._use_links = False  # type: ignore[attr-defined]

        def replaced(move: Any, source: Path, target: Path) -> None:
            written = source.stat().st_mtime_ns
            other = files.root / 'other'
            other.write_bytes(DATA[::-1])
            os.utime(other, ns=(written, written))
            move(source, target)
            other.replace(target)

        files.ops.rename = lambda source, target: replaced(os.rename, source, target)  # type: ignore[method-assign]
        files.ops.replace = lambda source, target: replaced(os.replace, source, target)  # type: ignore[method-assign]
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA)
        reader = download.reader()
        await reader.read(1000)

        await download.finish()

        with pytest.raises(DownloadRestartedError):
            await reader.read(1000)

    @pytest.mark.parametrize('how', ['link', 'placeholder', 'rename', 'overwrite'])
    async def test_a_file_that_takes_its_place_right_before_the_move(self, files: Rig, how: str):
        """Also with the same size and time. It is not what was received"""
        finaliser: Any = files.storage._finaliser
        finaliser._platform = 'win32' if how == 'rename' else 'linux'
        finaliser._use_links = how == 'link'
        files.ops.moves_open_files = how != 'rename'
        if how == 'overwrite':
            files.config = replace(files.config, download=replace(files.config.download, on_exists=OnExists.OVERWRITE))

        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA)
        reader = download.reader()
        await reader.read(1000)
        store_target = finaliser._store_target

        async def replaced(*args: Any) -> None:
            await store_target(*args)
            [source] = (files.root / 'downloads' / '.incomplete').iterdir()
            written = source.stat().st_mtime_ns
            other = files.root / 'other'
            other.write_bytes(DATA[::-1])
            os.utime(other, ns=(written, written))
            other.replace(source)

        finaliser._store_target = replaced

        with pytest.raises(OSError, match='is not the file that was received'):
            await download.finish()

        assert download.record.state is not TransferState.COMPLETE

    @pytest.mark.skipif(sys.platform == 'win32', reason="an open file is not looked at on Windows")
    async def test_a_number_that_changes_with_the_file_open(self, files: Rig, monkeypatch: pytest.MonkeyPatch):
        """As file systems do that make it of the path"""
        files.storage._finaliser._platform = 'linux'  # type: ignore[attr-defined]
        files.storage._finaliser._use_links = False  # type: ignore[attr-defined]
        stamp, stamp_open, read_at = files.ops.stamp, files.ops.stamp_open, files.ops.read_at

        def other(found: list[int] | None, path: Path) -> Any:
            return found if found is None or '.incomplete' in str(path) else [*found[:2], found[2] + 1]

        def read(path: Path, offset: int, size: int) -> Any:
            data, before, after = read_at(path, offset, size)
            return data, other(before, path), other(after, path)

        monkeypatch.setattr(files.ops, 'stamp', lambda path: other(stamp(path), path))
        monkeypatch.setattr(files.ops, 'stamp_open', lambda fd: other(stamp_open(fd), files.target))
        monkeypatch.setattr(files.ops, 'read_at', read)
        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA)
        reader = download.reader()
        first = await reader.read(1000)

        await download.finish()

        assert first + await rest(reader) == DATA

    @pytest.mark.parametrize('platform', ['linux', 'win32'])
    @pytest.mark.parametrize('across', [False, True])
    @pytest.mark.parametrize('renumbers', [False, True])
    async def test_the_move_itself_is_no_change(
        self, files: Rig, platform: str, across: bool, renumbers: bool, monkeypatch: pytest.MonkeyPatch
    ):
        """Also not to another disk, where the file is a copy, and not on a
        file system where the number of a file does not survive a move
        """
        if renumbers:
            monkeypatch.setattr(files.ops, 'rename', move_to_another_number)
            monkeypatch.setattr(files.ops, 'renumbers', lambda path: True)

        files.storage._finaliser._platform = platform  # type: ignore[attr-defined]
        if platform == 'win32':
            files.ops.moves_open_files = False

        if across:
            files.ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]

        download = Download(files, await files.transfers.download('alice', REMOTE))
        await download.begin()
        await download.receive(DATA)
        reader = download.reader()
        first = await reader.read(1000)

        await download.finish()

        assert first + await rest(reader) == DATA
