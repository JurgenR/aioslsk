"""The partial files of downloads on the file system"""

import asyncio
import errno
import json
import logging
import os
import threading
from pathlib import Path
import sys
from typing import Any

import pytest
import pytest_asyncio

from aioslsk._core.transfers.record import snapshot_of
from aioslsk._core.storage.filesystem import FileSystemDownloadStorage
from aioslsk._core.storage.finaliser import FinalisationRecord, Phase, Strategy
from aioslsk._model.config import DownloadConfig
from aioslsk._model.types import TransferId
from aioslsk._util.config_view import ConfigView
from tests.unit.core.transfers.helpers import FakeLog, FaultyOps, make_record
from tests.waiting import let_the_loop_run

INSTALL = 'abc123'
REMOTE = '@@m\\Artist\\Album\\track.flac'


class Setup:
    def __init__(self, root: Path, ops: FaultyOps | None = None) -> None:
        self.root = root
        self.ops = ops if ops is not None else FaultyOps()
        self.config = DownloadConfig(directory=root / 'downloads', min_free_space=0)
        self.storage = FileSystemDownloadStorage(ConfigView(lambda: self.config), INSTALL, ops=self.ops)

    @property
    def incomplete(self) -> Path:
        return self.root / 'downloads' / '.incomplete'

    def snapshot(self, transfer_id: int = 1, incomplete_path: Path | None = None, remote: str = REMOTE):
        return snapshot_of(make_record(transfer_id, remote, incomplete_path))


@pytest_asyncio.fixture
async def s(tmp_path: Path):
    setup = Setup(tmp_path)
    yield setup
    await setup.storage.close()


class TestOpen:
    async def test_a_first_attempt_makes_the_file(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)
        try:
            assert writer.offset == 0
            assert writer.incomplete_path == s.incomplete / f'{INSTALL}-1-track.flac'
            assert writer.incomplete_path.read_bytes() == b''
        finally:
            await writer.close()

    async def test_the_name_has_the_install_and_the_id(self, s: Setup):
        one = await s.storage.open_partial(s.snapshot(1), 1, resume=False)
        two = await s.storage.open_partial(s.snapshot(2), 1, resume=False)
        try:
            assert one.incomplete_path != two.incomplete_path
            assert {p.name for p in s.incomplete.iterdir()} == {f'{INSTALL}-1-track.flac', f'{INSTALL}-2-track.flac'}
        finally:
            await one.close()
            await two.close()

    async def test_a_name_that_is_too_long_still_fits_with_the_prefix(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(123456, remote='m\\' + 'é' * 300 + '.flac'), 1, resume=False)
        try:
            assert writer.incomplete_path is not None
            assert len(writer.incomplete_path.name.encode()) <= 255
            assert writer.incomplete_path.name.startswith(f'{INSTALL}-123456-')
            assert writer.incomplete_path.name.endswith('.flac')
        finally:
            await writer.close()

    async def test_what_a_peer_chose_stays_in_the_folder(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(remote='m\\..\\..\\CON:x*'), 1, resume=False)
        try:
            assert writer.incomplete_path is not None
            assert writer.incomplete_path.parent == s.incomplete
        finally:
            await writer.close()

    async def test_data_is_appended_and_counted(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)
        await writer.write(b'hello')
        await writer.write(b'world')
        await writer.flush()
        await writer.close()

        assert writer.incomplete_path is not None
        assert writer.incomplete_path.read_bytes() == b'helloworld'
        assert len(s.storage) == 0

    async def test_the_file_is_synced_when_it_is_closed(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)
        await writer.write(b'x')
        await writer.close()

        assert s.ops.calls.index('fsync') < s.ops.calls.index('close')

    async def test_closing_twice_is_fine_and_writing_after_it_is_not(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)
        await writer.close()
        await writer.close()

        with pytest.raises(ValueError):
            await writer.write(b'x')

    async def test_without_a_download_directory_there_is_nowhere(self, s: Setup):
        s.config = DownloadConfig()

        with pytest.raises(OSError, match="no download directory"):
            await s.storage.open_partial(s.snapshot(), 10, resume=False)

    async def test_the_incomplete_folder_can_be_somewhere_else(self, s: Setup, tmp_path: Path):
        s.config = DownloadConfig(
            directory=tmp_path / 'd', incomplete_directory=tmp_path / 'elsewhere', min_free_space=0
        )

        writer = await s.storage.open_partial(s.snapshot(), 1, resume=False)
        await writer.close()

        assert writer.incomplete_path == tmp_path / 'elsewhere' / f'{INSTALL}-1-track.flac'


class TestResume:
    async def start(self, s: Setup, data: bytes) -> Path:
        writer = await s.storage.open_partial(s.snapshot(), 100, resume=False)
        await writer.write(data)
        await writer.close()
        assert writer.incomplete_path is not None
        return writer.incomplete_path

    async def test_the_data_that_is_there_is_continued(self, s: Setup):
        path = await self.start(s, b'0123456789')

        writer = await s.storage.open_partial(s.snapshot(incomplete_path=path), 100, resume=True)
        await writer.write(b'abc')
        await writer.close()

        assert writer.offset == 10
        assert path.read_bytes() == b'0123456789abc'

    async def test_without_the_permission_it_starts_over(self, s: Setup):
        path = await self.start(s, b'0123456789')

        writer = await s.storage.open_partial(s.snapshot(incomplete_path=path), 100, resume=False)
        await writer.write(b'abc')
        await writer.close()

        assert writer.offset == 0
        assert path.read_bytes() == b'abc'

    async def test_a_file_that_is_longer_than_the_download_starts_over(self, s: Setup):
        path = await self.start(s, b'0123456789')
        path.write_bytes(b'x' * 150)  # changed outside of the library

        writer = await s.storage.open_partial(s.snapshot(incomplete_path=path), 100, resume=True)
        await writer.write(b'abc')
        await writer.close()

        assert writer.offset == 0
        assert path.read_bytes() == b'abc'

    async def test_a_file_of_exactly_the_size_is_continued_at_its_end(self, s: Setup):
        path = await self.start(s, b'x' * 100)

        writer = await s.storage.open_partial(s.snapshot(incomplete_path=path), 100, resume=True)
        await writer.close()

        assert writer.offset == 100

    async def test_a_file_that_is_gone_starts_empty(self, s: Setup):
        path = await self.start(s, b'0123456789')
        path.unlink()

        writer = await s.storage.open_partial(s.snapshot(incomplete_path=path), 100, resume=True)
        await writer.close()

        assert writer.offset == 0

    async def test_an_orphan_with_the_name_is_truncated_and_never_continued(self, s: Setup):
        s.incomplete.mkdir(parents=True)
        orphan = s.incomplete / f'{INSTALL}-1-track.flac'
        orphan.write_bytes(b'from a database that was lost')

        writer = await s.storage.open_partial(s.snapshot(), 100, resume=False)
        await writer.close()

        assert writer.offset == 0
        assert orphan.read_bytes() == b''

    async def test_data_in_another_folder_is_removed_when_it_starts_over(self, s: Setup, tmp_path: Path):
        old = tmp_path / 'old'
        old.mkdir()
        stale = old / f'{INSTALL}-1-track.flac'
        stale.write_bytes(b'old data')

        writer = await s.storage.open_partial(s.snapshot(incomplete_path=stale), 100, resume=False)
        await writer.close()

        assert not stale.exists()
        assert writer.incomplete_path == s.incomplete / f'{INSTALL}-1-track.flac'

    async def test_data_in_another_folder_is_continued_where_it_is(self, s: Setup, tmp_path: Path):
        old = tmp_path / 'old'
        old.mkdir()
        kept = old / f'{INSTALL}-1-track.flac'
        kept.write_bytes(b'12345')

        writer = await s.storage.open_partial(s.snapshot(incomplete_path=kept), 100, resume=True)
        await writer.close()

        assert writer.incomplete_path == kept
        assert writer.offset == 5

    @pytest.mark.skipif(sys.platform == 'win32', reason="links need a privilege on Windows")
    async def test_a_link_in_the_folder_is_not_followed(self, s: Setup, tmp_path: Path):
        s.incomplete.mkdir(parents=True)
        secret = tmp_path / 'secret'
        secret.write_bytes(b'do not touch')
        link = s.incomplete / f'{INSTALL}-1-track.flac'
        link.symlink_to(secret)

        with pytest.raises(OSError):
            await s.storage.open_partial(s.snapshot(incomplete_path=link), 100, resume=True)

        assert secret.read_bytes() == b'do not touch'


class TestFaults:
    async def test_a_write_that_stops_half_way_is_cut_back(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr('aioslsk._core.storage.filesystem.WRITE_SIZE', 4)
        writer = await s.storage.open_partial(s.snapshot(), 100, resume=False)
        await writer.write(b'abcd')
        s.ops.fail('write', OSError(errno.ENOSPC, 'no space left'), after=1)

        with pytest.raises(OSError) as caught:
            await writer.write(b'12345678')

        assert caught.value.errno == errno.ENOSPC
        await writer.close()
        assert writer.incomplete_path is not None
        # The first part of the chunk went in and was taken out again
        assert writer.incomplete_path.read_bytes() == b'abcd'

    async def test_the_next_write_after_a_failure_goes_on_from_where_it_was(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 100, resume=False)
        await writer.write(b'abcd')
        s.ops.fail('write', PermissionError(errno.EACCES, 'denied'))

        with pytest.raises(PermissionError):
            await writer.write(b'xx')
        await writer.write(b'efgh')
        await writer.close()

        assert writer.incomplete_path is not None
        assert writer.incomplete_path.read_bytes() == b'abcdefgh'

    async def test_a_folder_that_cannot_be_made(self, s: Setup):
        s.ops.fail('makedirs', PermissionError(errno.EACCES, 'denied'))

        with pytest.raises(PermissionError):
            await s.storage.open_partial(s.snapshot(), 1, resume=False)

        assert len(s.storage) == 0

    async def test_a_file_that_cannot_be_created(self, s: Setup):
        s.ops.fail('open_new', OSError(errno.EROFS, 'read-only file system'))

        with pytest.raises(OSError) as caught:
            await s.storage.open_partial(s.snapshot(), 1, resume=False)

        assert caught.value.errno == errno.EROFS
        assert len(s.storage) == 0

    async def test_a_file_that_cannot_be_synced_is_still_closed(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 1, resume=False)
        s.ops.fail('fsync', OSError(errno.EIO, 'input/output error'))

        with pytest.raises(OSError):
            await writer.close()

        assert 'close' in s.ops.calls
        assert len(s.storage) == 0


class TestFreeSpace:
    async def test_without_room_the_download_does_not_start(self, s: Setup):
        s.ops.free_space = lambda path: 50  # type: ignore[method-assign]

        with pytest.raises(OSError) as caught:
            await s.storage.open_partial(s.snapshot(), 100, resume=False)

        assert caught.value.errno == errno.ENOSPC
        assert len(s.storage) == 0

    async def test_the_part_that_is_there_is_not_needed_again(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 100, resume=False)
        await writer.write(b'x' * 90)
        await writer.close()
        s.ops.free_space = lambda path: 10  # type: ignore[method-assign]

        again = await s.storage.open_partial(s.snapshot(incomplete_path=writer.incomplete_path), 100, resume=True)
        await again.close()

        assert again.offset == 90

    async def test_what_has_to_stay_free_is_kept(self, s: Setup):
        s.config = DownloadConfig(directory=s.config.directory, min_free_space=1000)
        s.ops.free_space = lambda path: 1050  # type: ignore[method-assign]

        with pytest.raises(OSError):
            await s.storage.open_partial(s.snapshot(), 100, resume=False)

        s.ops.free_space = lambda path: 1100  # type: ignore[method-assign]
        writer = await s.storage.open_partial(s.snapshot(), 100, resume=False)
        await writer.close()

    async def test_downloads_that_run_together_do_not_share_the_room(self, s: Setup):
        s.ops.free_space = lambda path: 1000  # type: ignore[method-assign]
        first = await s.storage.open_partial(s.snapshot(1), 600, resume=False)

        with pytest.raises(OSError) as caught:
            await s.storage.open_partial(s.snapshot(2), 600, resume=False)

        assert caught.value.errno == errno.ENOSPC
        await first.close()
        # The first one is over, the room is free again
        second = await s.storage.open_partial(s.snapshot(2), 600, resume=False)
        await second.close()

    async def test_what_the_other_has_received_is_not_counted_again(self, s: Setup):
        s.ops.free_space = lambda path: 1000  # type: ignore[method-assign]
        first = await s.storage.open_partial(s.snapshot(1), 600, resume=False)
        await first.write(b'x' * 500)

        second = await s.storage.open_partial(s.snapshot(2), 600, resume=False)

        await second.close()
        await first.close()


class TestDiscard:
    async def test_the_partial_file_goes(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)
        await writer.close()
        assert writer.incomplete_path is not None

        await s.storage.discard(s.snapshot(incomplete_path=writer.incomplete_path), FakeLog())

        assert not writer.incomplete_path.exists()

    async def test_a_file_that_is_open_is_closed_first(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)

        await s.storage.discard(s.snapshot(incomplete_path=writer.incomplete_path), FakeLog())

        assert len(s.storage) == 0

    async def test_the_file_of_the_name_is_found_without_a_stored_path(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)
        await writer.close()
        assert writer.incomplete_path is not None

        await s.storage.discard(s.snapshot(), FakeLog())

        assert not writer.incomplete_path.exists()

    async def test_a_staging_copy_and_the_record_go_too(self, s: Setup, tmp_path: Path):
        staging = tmp_path / 'target' / f'.{INSTALL}-1.tmp'
        staging.parent.mkdir()
        staging.write_bytes(b'copy')
        record = json.dumps(
            {
                'expected_size': 4,
                'phase': 'STAGED',
                'source': 'x',
                'staging': str(staging),
                'strategy': 'link',
                'target': None,
            }
        )
        log = FakeLog(record)

        await s.storage.discard(s.snapshot(), log)

        assert not staging.exists()
        assert log.data is None

    async def test_nothing_there_is_fine(self, s: Setup):
        await s.storage.discard(s.snapshot(), FakeLog())


class TestRead:
    async def test_what_was_written_is_there_at_once(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)
        await writer.write(b'hello')
        snapshot = s.snapshot(incomplete_path=writer.incomplete_path)

        assert await s.storage.stored_size(snapshot) == 5
        assert (await s.storage.read_at(snapshot, 1, 3)).data == b'ell'
        assert (await s.storage.read_at(snapshot, 3, 100)).data == b'lo'
        assert (await s.storage.read_at(snapshot, 5, 100)).data == b''
        await writer.close()

    async def test_nothing_there(self, s: Setup):
        for path in (None, s.incomplete / 'gone'):
            assert await s.storage.stored_size(s.snapshot(incomplete_path=path)) == 0
            with pytest.raises(FileNotFoundError):
                await s.storage.read_at(s.snapshot(incomplete_path=path), 0, 10)

    async def test_nothing_is_left_of_the_turns(self, s: Setup):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)
        await writer.write(b'hello')
        snapshot = s.snapshot(incomplete_path=writer.incomplete_path)

        reads = await asyncio.gather(*(s.storage.read_at(snapshot, offset, 1) for offset in range(5)))
        await s.storage.discard(snapshot, FakeLog())

        assert b''.join(read.data for read in reads) == b'hello'
        assert len(s.storage._turns) == 0


class TestCleanup:
    def make(self, folder: Path, *names: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        for name in names:
            (folder / name).write_bytes(b'x')

    async def test_files_of_transfers_that_are_over_go(self, s: Setup):
        self.make(s.incomplete, f'{INSTALL}-1-a.flac', f'{INSTALL}-2-b.flac', f'{INSTALL}-3-c.flac')

        await s.storage.cleanup({2}, [])

        assert {p.name for p in s.incomplete.iterdir()} == {f'{INSTALL}-2-b.flac'}

    async def test_a_file_that_cannot_be_removed_does_not_stop_the_others(
        self, s: Setup, caplog: pytest.LogCaptureFixture
    ):
        self.make(s.incomplete, f'{INSTALL}-1-a.flac', f'{INSTALL}-2-b.flac')
        s.ops.fail('unlink', PermissionError(errno.EACCES, 'denied'))

        await s.storage.cleanup(set(), [])

        assert len(list(s.incomplete.iterdir())) == 1
        assert "failed to remove" in caplog.text

    async def test_the_files_of_another_installation_are_left_alone(self, s: Setup, caplog: pytest.LogCaptureFixture):
        self.make(s.incomplete, 'zzz999-1-a.flac', 'zzz999-2-b.flac', f'{INSTALL}-1-mine.flac')

        with caplog.at_level(logging.INFO):
            await s.storage.cleanup(set(), [])

        assert {p.name for p in s.incomplete.iterdir()} == {'zzz999-1-a.flac', 'zzz999-2-b.flac'}
        assert "ignored 2 incomplete files" in caplog.text

    async def test_files_that_do_not_look_like_ours_stay(self, s: Setup):
        self.make(s.incomplete, 'notes.txt', f'{INSTALL}-x-a.flac', f'{INSTALL}1-a', f'{INSTALL}-1')

        await s.storage.cleanup(set(), [])

        assert len(list(s.incomplete.iterdir())) == 4

    async def test_folders_and_what_is_in_them_stay(self, s: Setup):
        self.make(s.incomplete / f'{INSTALL}-1-folder', f'{INSTALL}-9-inside')

        await s.storage.cleanup(set(), [])

        assert (s.incomplete / f'{INSTALL}-1-folder' / f'{INSTALL}-9-inside').exists()

    @pytest.mark.skipif(sys.platform == 'win32', reason="links need a privilege on Windows")
    async def test_a_link_is_not_followed(self, s: Setup, tmp_path: Path):
        self.make(s.incomplete)
        target = tmp_path / 'precious'
        target.write_bytes(b'x')
        (s.incomplete / f'{INSTALL}-1-link').symlink_to(target)

        await s.storage.cleanup(set(), [])

        assert target.exists()

    async def test_the_folders_of_stored_transfers_are_searched_too(self, s: Setup, tmp_path: Path):
        elsewhere = tmp_path / 'elsewhere'
        self.make(elsewhere, f'{INSTALL}-5-a.flac', f'{INSTALL}-6-b.flac')

        await s.storage.cleanup({6}, [elsewhere])

        assert {p.name for p in elsewhere.iterdir()} == {f'{INSTALL}-6-b.flac'}

    async def test_staging_copies_of_transfers_that_are_over_go(self, s: Setup, tmp_path: Path):
        folder = tmp_path / 'target'
        self.make(folder, f'.{INSTALL}-1.tmp', f'.{INSTALL}-2.tmp', 'keep.txt')

        await s.storage.cleanup({2}, [folder])

        assert {p.name for p in folder.iterdir()} == {f'.{INSTALL}-2.tmp', 'keep.txt'}

    async def test_a_folder_that_is_not_there_is_fine(self, s: Setup, tmp_path: Path):
        await s.storage.cleanup(set(), [tmp_path / 'nothing'])

    async def test_without_a_download_directory_only_the_given_folders_count(self, s: Setup, tmp_path: Path):
        s.config = DownloadConfig()
        folder = tmp_path / 'x'
        self.make(folder, f'{INSTALL}-1-a')

        await s.storage.cleanup(set(), [folder])

        assert list(folder.iterdir()) == []


def test_the_storage_says_what_it_can_do():
    assert FileSystemDownloadStorage.resumable and FileSystemDownloadStorage.persistent
    assert os.name  # keep the import used on every platform


class TestCleanupOfTargets:
    async def test_only_the_staging_copies_of_this_installation_are_searched_for(self, s: Setup, tmp_path: Path):
        library = tmp_path / 'library'
        library.mkdir()
        (library / f'.{INSTALL}-1.tmp').write_bytes(b'x')
        (library / f'{INSTALL}-1-song.mp3').write_bytes(b'somebody\'s own file')
        (library / '.zzz999-1.tmp').write_bytes(b'x')

        await s.storage.cleanup(set(), [], [library])

        assert {p.name for p in library.iterdir()} == {f'{INSTALL}-1-song.mp3', '.zzz999-1.tmp'}

    async def test_the_staging_copy_of_a_download_that_is_live_stays(self, s: Setup, tmp_path: Path):
        library = tmp_path / 'library'
        library.mkdir()
        (library / f'.{INSTALL}-1.tmp').write_bytes(b'x')

        await s.storage.cleanup({1}, [], [library])

        assert (library / f'.{INSTALL}-1.tmp').exists()


class GateOps(FaultyOps):
    """Holds the opening of a new file after the descriptor exists"""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Semaphore(0)
        self.release = threading.Event()
        self.hold = True
        self.descriptors: list[int] = []

    def open_new(self, path: Path) -> int:
        fd = super().open_new(path)
        self.descriptors.append(fd)
        if self.hold:
            self.entered.release()
            assert self.release.wait(10)

        return fd


def is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False

    return True


class TestCancelledOpen:
    @pytest_asyncio.fixture
    async def g(self, tmp_path: Path):
        setup = Setup(tmp_path, GateOps())
        yield setup
        await setup.storage.close()

    async def entered(self, g: Setup) -> None:
        await asyncio.get_running_loop().run_in_executor(None, g.ops.entered.acquire, True, 10)  # type: ignore[attr-defined]

    async def test_the_file_that_nobody_was_given_is_closed(self, g: Setup):
        task = asyncio.ensure_future(g.storage.open_partial(g.snapshot(), 10, resume=False))
        await self.entered(g)
        (fd,) = g.ops.descriptors  # type: ignore[attr-defined]
        assert is_open(fd)

        task.cancel()
        g.ops.release.set()  # type: ignore[attr-defined]
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not is_open(fd)
        assert len(g.storage) == 0
        assert g.storage._opening == {}

    async def test_it_is_closed_also_when_the_cancel_comes_twice(self, g: Setup):
        task = asyncio.ensure_future(g.storage.open_partial(g.snapshot(), 10, resume=False))
        await self.entered(g)
        (fd,) = g.ops.descriptors  # type: ignore[attr-defined]

        task.cancel()
        await let_the_loop_run()
        task.cancel()
        g.ops.release.set()  # type: ignore[attr-defined]
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not is_open(fd)

    async def test_a_file_that_is_continued_is_closed_too(self, g: Setup):
        g.ops.hold = False  # type: ignore[attr-defined]
        g.incomplete.mkdir(parents=True)
        (g.incomplete / f'{INSTALL}-1-track.flac').write_bytes(b'started')
        gate = threading.Event()
        original = g.ops.open_append

        def held(path):
            fd = original(path)
            g.ops.descriptors.append(fd)  # type: ignore[attr-defined]
            g.ops.entered.release()  # type: ignore[attr-defined]
            assert gate.wait(10)
            return fd

        g.ops.open_append = held  # type: ignore[method-assign]
        task = asyncio.ensure_future(g.storage.open_partial(g.snapshot(), 10, resume=True))
        await self.entered(g)
        fd = g.ops.descriptors[-1]  # type: ignore[attr-defined]

        task.cancel()
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not is_open(fd)

    async def test_an_open_that_works_is_registered_and_closes_normally(self, g: Setup):
        g.ops.hold = False  # type: ignore[attr-defined]

        writer = await g.storage.open_partial(g.snapshot(), 10, resume=False)

        assert len(g.storage) == 1
        await writer.close()
        assert len(g.storage) == 0


class TestOpeningTogether:
    @pytest_asyncio.fixture
    async def g(self, tmp_path: Path):
        setup = Setup(tmp_path, GateOps())
        setup.ops.free_space = lambda path: 100  # type: ignore[method-assign]
        yield setup
        await setup.storage.close()

    async def test_the_second_counts_the_first_that_is_still_opening(self, g: Setup):
        first = asyncio.ensure_future(g.storage.open_partial(g.snapshot(1), 70, resume=False))
        await asyncio.get_running_loop().run_in_executor(None, g.ops.entered.acquire, True, 10)  # type: ignore[attr-defined]

        with pytest.raises(OSError) as caught:
            await g.storage.open_partial(g.snapshot(2), 70, resume=False)

        assert caught.value.errno == errno.ENOSPC
        g.ops.release.set()  # type: ignore[attr-defined]
        writer = await first
        await writer.close()
        assert g.storage._opening == {}

    async def test_one_that_failed_gives_its_room_back(self, g: Setup):
        g.ops.hold = False  # type: ignore[attr-defined]
        g.ops.fail('open_new', OSError(errno.EIO, 'input/output error'))
        with pytest.raises(OSError):
            await g.storage.open_partial(g.snapshot(1), 70, resume=False)

        writer = await g.storage.open_partial(g.snapshot(2), 70, resume=False)

        await writer.close()

    async def test_opening_twice_for_the_same_transfer_does_not_count_against_itself(self, g: Setup):
        g.ops.hold = False  # type: ignore[attr-defined]
        first = await g.storage.open_partial(g.snapshot(1), 70, resume=False)
        await first.close()

        again = await g.storage.open_partial(g.snapshot(1), 70, resume=False)

        await again.close()


class TestAdoptExisting:
    async def find(self, s: Setup, files: dict[str, int], size: int = 5, name: str = 'track.flac') -> str | None:
        folder = s.root / 'downloads'
        folder.mkdir()
        for file, length in files.items():
            (folder / file).write_bytes(b'x' * length)

        return await self.adopt(s, folder / name, size)

    async def adopt(self, s: Setup, target: Path, size: int, **stored: Any) -> str | None:
        log = FakeLog()
        adopted = await s.storage.adopt_existing(s.snapshot(**stored), size, target, log)
        assert adopted is bool(log.committed)
        return log.committed[0].name if log.committed else None  # type: ignore[union-attr]

    async def test_the_name_with_the_size(self, s: Setup):
        assert await self.find(s, {'track.flac': 5, 'track (1).flac': 5}) == 'track.flac'

    async def test_a_number_when_the_name_has_another_size(self, s: Setup):
        assert await self.find(s, {'track.flac': 4, 'track (2).flac': 5, 'track (10).flac': 5}) == 'track (2).flac'

    async def test_a_number_when_the_name_is_gone(self, s: Setup):
        assert await self.find(s, {'track (3).flac': 5}) == 'track (3).flac'

    async def test_a_name_that_only_looks_like_it(self, s: Setup):
        files = {'track (a).flac': 5, 'track (0).flac': 5, 'track (1).flac.txt': 5, 'my track (1).flac': 5}

        assert await self.find(s, files) is None

    async def test_a_name_with_characters_that_mean_something_in_a_pattern(self, s: Setup):
        assert await self.find(s, {'a+b [x] (1).flac': 5}, name='a+b [x].flac') == 'a+b [x] (1).flac'

    async def test_a_folder_is_not_a_file(self, s: Setup):
        folder = s.root / 'downloads'
        (folder / 'track.flac').mkdir(parents=True)

        assert await self.adopt(s, folder / 'track.flac', (folder / 'track.flac').stat().st_size) is None

    async def test_a_folder_that_is_not_there(self, s: Setup):
        assert await self.adopt(s, s.root / 'nowhere' / 'track.flac', 5) is None

    async def test_capitals_matter_where_they_matter_to_the_disk(self, s: Setup):
        found = await self.find(s, {'TRACK (1).flac': 5})

        same = (s.root / 'downloads' / 'track (1).flac').exists()
        assert (found is not None) == same

    async def partial(self, s: Setup) -> Path:
        writer = await s.storage.open_partial(s.snapshot(), 5, resume=False)
        await writer.write(b'x' * 5)
        await writer.close()
        assert writer.incomplete_path is not None
        return writer.incomplete_path

    async def test_the_partial_file_itself_is_not_one(self, s: Setup):
        partial = await self.partial(s)

        assert await self.adopt(s, partial, 5, incomplete_path=partial) is None
        assert partial.exists()

    @pytest.mark.parametrize('name', ['track.flac', 'track (1).flac'])
    async def test_a_symbolic_link_is_not_one(self, s: Setup, name: str):
        partial = await self.partial(s)
        target = s.root / 'downloads' / 'track.flac'
        try:
            target.with_name(name).symlink_to(partial)
        except OSError:
            pytest.skip('no symbolic links here')

        assert await self.adopt(s, target, 5, incomplete_path=partial) is None
        assert partial.exists()

    async def test_a_folder_that_leads_to_the_partial_files(self, s: Setup):
        partial = await self.partial(s)
        try:
            (s.root / 'other').symlink_to(partial.parent, target_is_directory=True)
        except OSError:
            pytest.skip('no symbolic links here')

        assert await self.adopt(s, s.root / 'other' / partial.name, 5, incomplete_path=partial) is None
        assert partial.exists()

    async def test_the_partial_file_of_another_download_is_not_one(self, s: Setup):
        other = s.root / 'downloads' / '.incomplete' / f'{INSTALL}-2-track.flac'
        other.parent.mkdir(parents=True)
        other.write_bytes(b'x' * 5)

        assert await self.adopt(s, other, 5) is None

    async def test_the_empty_file_that_holds_the_name_is_not_one(self, s: Setup):
        """For a file of no bytes it has the right size"""
        target = s.root / 'downloads' / 'track.flac'
        target.parent.mkdir()
        target.touch()
        own = [target.stat().st_dev, target.stat().st_ino]
        log = FakeLog(
            FinalisationRecord(
                Strategy.PLACEHOLDER, 'x', None, str(target), 0, Phase.TARGET_RESERVED, target_identity=own
            ).dumps()
        )

        assert await s.storage.adopt_existing(s.snapshot(), 0, target, log) is False
        assert log.committed == []

    async def test_what_an_earlier_try_left_goes_and_the_file_stays(self, s: Setup):
        partial = await self.partial(s)
        folder = s.root / 'downloads'
        (folder / 'track.flac').write_bytes(b'y' * 5)
        staging = folder / f'.{INSTALL}-1.tmp'
        staging.write_bytes(b'x' * 5)
        placeholder = folder / 'elsewhere.flac'
        placeholder.touch()
        log = FakeLog(
            FinalisationRecord(
                Strategy.PLACEHOLDER,
                str(partial),
                str(staging),
                str(placeholder),
                5,
                Phase.TARGET_RESERVED,
                target_identity=[placeholder.stat().st_dev, placeholder.stat().st_ino],
            ).dumps()
        )
        commit = log.commit

        async def dropping(local_path: Path | None, version: object = None) -> None:
            await commit(local_path)
            log.data = None  # as the completed transfer does

        log.commit = dropping  # type: ignore[method-assign]

        assert await s.storage.adopt_existing(s.snapshot(incomplete_path=partial), 5, folder / 'track.flac', log)

        assert sorted(path.name for path in folder.iterdir()) == ['.incomplete', 'track.flac']
        assert list((folder / '.incomplete').iterdir()) == []

    @pytest.mark.parametrize(('owner', 'phase', 'found'), [
        (1, Phase.TARGET_RESERVED, 'track.flac'),
        (2, Phase.TARGET_RESERVED, None),
        (2, Phase.MOVED, None),
        (2, Phase.STAGED, 'track.flac'),
    ])
    async def test_a_file_that_a_download_is_not_done_with(
        self, s: Setup, owner: int, phase: Phase, found: str | None
    ):
        """It is the file of that one, which can still throw it away"""
        target = s.root / 'downloads' / 'track.flac'
        data = FinalisationRecord(Strategy.LINK, 'x', None, str(target), 5, phase).dumps()
        s.storage.unsettled = lambda: [(TransferId(owner), data), (TransferId(9), 'of another version')]

        assert await self.find(s, {'track.flac': 5}) == found


class TestAFileWithTwoNames:
    """Starting over does not touch a file that was put in its place"""

    @pytest.mark.parametrize(('size', 'resume'), [(20, False), (20, True), (5, True)])
    async def test_it_keeps_its_content(self, s: Setup, size: int, resume: bool):
        writer = await s.storage.open_partial(s.snapshot(), 10, resume=False)
        await writer.write(b'0123456789')
        await writer.close()
        partial = writer.incomplete_path
        assert partial is not None
        placed = s.root / 'track.flac'
        placed.hardlink_to(partial)

        again = await s.storage.open_partial(s.snapshot(incomplete_path=partial), size, resume=resume)
        assert again.offset == 0
        await again.write(b'new')
        await again.close()

        assert placed.read_bytes() == b'0123456789'
        assert partial.read_bytes() == b'new'
