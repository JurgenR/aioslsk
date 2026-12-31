"""Scanning real directories into the real index"""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
import os
from pathlib import Path
import shutil
import sys
import threading

import pytest
import pytest_asyncio

from aioslsk._core.shares import scanner as scanner_module
from aioslsk._core.shares.catalog import ScanState
from aioslsk._core.shares.layout import ScanTarget
from aioslsk._core.shares.metadata import decode_attributes
from aioslsk._core.shares.scanner import Scanner
from aioslsk._model.config import ExcludeRules
from aioslsk._model.enums import ShareStatus
from aioslsk._model.errors import StoreError
from aioslsk._model.events import Event, ScanFinished, ScanProgressed, ScanStarted
from aioslsk._model.shares import AudioAttributes, ScanResult
from aioslsk._store.db import Database
from aioslsk._store.search_query import SearchQuery
from aioslsk._store.shares_index import SharesIndex
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.waiting import eventually, let_the_loop_run


class Extractor:
    """Gives the size of the file as its bitrate, and remembers the files"""

    version = '1'

    def __init__(self) -> None:
        self.read: list[str] = []
        self.before: Callable[[Path], object] = lambda path: None

    def __call__(self, path: Path) -> AudioAttributes | None:
        self.before(path)
        self.read.append(path.name)
        if path.suffix == '.txt':
            return None

        if path.suffix == '.bad':
            raise ValueError("broken")

        return AudioAttributes(bitrate=path.stat().st_size)


class Gate:
    """Holds the thread of the scan"""

    def __init__(self) -> None:
        self.reached = threading.Event()
        self.release = threading.Event()

    def __call__(self, *args: object) -> None:
        self.reached.set()
        assert self.release.wait(10)


class Harness:
    def __init__(self, tmp_path: Path, index: SharesIndex, scope: TaskScope, clock: ManualClock) -> None:
        self.root = tmp_path
        self.index = index
        self.clock = clock
        self.targets: dict[int, ScanTarget] = {}
        self.states: dict[int, ScanState] = {}
        self.extractor = Extractor()
        self.events: list[Event] = []
        self.changes = 0
        self.reads = 0
        self.scope = scope
        self.scanner = self.make()

    def make(self) -> Scanner:
        return Scanner(
            self.index,
            self,
            self.extractor,
            self.events.append,
            self.scope,
            self.clock,
        )

    def scan_state(self, share_id: int) -> ScanState | None:
        return self.states.get(share_id)

    @property
    def scanning(self) -> frozenset[int]:
        return frozenset(key for key, state in self.states.items() if state.active)

    async def reload(self) -> None:
        self.states = {row.id: ScanState(scanned_at=row.scanned_at) for row in await self.index.shares()}

    async def ready_target(self, share_id: int) -> ScanTarget | None:
        return self.targets.get(share_id)

    async def refresh_counts(self, *, may_wait: bool) -> None:
        self.changes += 1
        self.may_wait = may_wait

    def attributes_changed(self) -> None:
        self.reads += 1

    async def share(self, name: str, **fields) -> int:
        path = self.root / name
        path.mkdir(exist_ok=True)
        share_id = await self.index.add_share(str(path))
        target = ScanTarget(share_id, path, (), ExcludeRules(), True, frozenset(), None)
        self.targets[share_id] = replace(target, **fields)
        self.states[share_id] = ScanState()
        return share_id

    def write(self, path: str, text: str = 'x', modified: int = 1) -> Path:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        # In seconds: a file system does not keep every nanosecond
        os.utime(file, (modified, modified))
        return file

    async def files(self, share_id: int) -> dict[str, int | None]:
        """The files in the index, with their bitrate"""
        files = await self.index.files(share_id, after=0, limit=10_000)
        return {file.path: decode_attributes(file.attributes).bitrate for file in files}


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(ConfigView.fixed(tmp_path / 'data'))
    await database.open()
    yield database
    await database.close()


@pytest_asyncio.fixture
async def h(tmp_path: Path, database: Database, scope: TaskScope, clock: ManualClock) -> AsyncIterator[Harness]:
    index = SharesIndex(database)
    await index.open()
    harness = Harness(tmp_path, index, scope, clock)
    yield harness
    await harness.scanner.close()


@pytest_asyncio.fixture
async def music(h: Harness) -> int:
    return await h.share('music')


class TestScanning:
    async def test_everything_is_found(self, h: Harness, music: int):
        h.write('music/a/1.mp3', 'xxx')
        h.write('music/b/c/2.txt')
        h.write('music/3.bad')
        h.write('music/Thumbs.db')

        result = await h.scanner.scan()

        assert await h.files(music) == {'a\\1.mp3': 3, 'b\\c\\2.txt': None, '3.bad': None}
        share = result.shares[0]
        assert (share.status, share.added, share.path) == (ShareStatus.READY, 3, h.root / 'music')
        assert (result.metadata_read, result.metadata_failed, result.excluded, result.cancelled) == (2, 1, 1, False)
        assert (await h.index.shares())[0].scanned_at == h.clock.time()
        # For the files, and for what was read of them
        # The attributes are not counted
        assert h.changes == 1
        assert h.reads >= 1

    async def test_only_what_changed_is_read_again(self, h: Harness, music: int):
        for name in ('same', 'bigger', 'newer', 'gone', 'a/gone', 'b/c/gone', 'same.txt', 'same.bad'):
            h.write(f'music/{name}')

        await h.scanner.scan()
        h.extractor.read.clear()
        h.write('music/bigger', 'xx')
        h.write('music/newer', modified=2)
        h.write('music/new')
        for name in ('gone', 'a/gone', 'b/c/gone'):
            (h.root / 'music' / name).unlink()
        (h.root / 'music' / 'a').rmdir()

        result = await h.scanner.scan()

        assert sorted(h.extractor.read) == ['bigger', 'new', 'newer']
        share = result.shares[0]
        assert (share.added, share.updated, share.removed, share.unchanged) == (1, 2, 3, 3)
        assert set(await h.files(music)) == {'same', 'bigger', 'newer', 'new', 'same.txt', 'same.bad'}

    async def test_nothing_changed(self, h: Harness, music: int):
        h.write('music/a')
        await h.scanner.scan()
        h.changes = 0

        result = await h.scanner.scan()

        assert (result.metadata_read, result.shares[0].unchanged, h.changes) == (0, 1, 0)

    async def test_everything_is_read_when_asked(self, h: Harness, music: int):
        other = await h.share('other')
        h.write('music/a')
        h.write('other/b')
        await h.scanner.scan()
        h.extractor.read.clear()

        await h.scanner.scan([music], full=True)
        assert h.extractor.read == ['a']

        await h.scanner.scan(full=True)
        assert sorted(h.extractor.read) == ['a', 'a', 'b']
        assert await h.files(other) == {'b': 1}

    async def test_another_version_of_the_extractor(self, h: Harness, music: int):
        h.write('music/a')
        await h.scanner.scan()
        h.extractor.version = '2'

        result = await h.scanner.scan()

        assert result.metadata_read == 1

    async def test_only_the_shares_that_are_asked_for(self, h: Harness, music: int):
        other = await h.share('other')
        h.write('music/a')
        h.write('other/b')

        result = await h.scanner.scan([other, 99])

        assert [share.share_id for share in result.shares] == [other]
        assert await h.files(music) == {}

    async def test_many_files_and_folders(self, h: Harness, music: int, monkeypatch: pytest.MonkeyPatch):
        for name in ('STORE_FILES', 'READ_FOLDERS', 'READ_ATTRIBUTES'):
            monkeypatch.setattr(scanner_module, name, 3)

        for folder in range(10):
            for file in range(folder):
                h.write(f'music/{folder}/{file}')

        await h.scanner.scan()
        assert len(await h.files(music)) == 45
        assert set((await h.files(music)).values()) == {1}

        for folder in range(2, 10):
            for file in range(1, folder):
                (h.root / 'music' / str(folder) / str(file)).unlink()

        result = await h.scanner.scan()
        assert result.shares[0].removed == 36
        assert len(await h.files(music)) == 9

    async def test_the_events(self, h: Harness, music: int):
        h.write('music/a')

        result = await h.scanner.scan()

        assert h.events == [ScanStarted((music,)), ScanProgressed(music, 1, 1, 1), ScanFinished(result)]


class TestParts:
    """Scanning some files and folders of a share"""

    @pytest_asyncio.fixture
    async def music(self, h: Harness) -> int:
        share_id = await h.share('music')
        for name in ('1', 'a/1', 'a/2', 'a/b/1', 'ab/1'):
            h.write(f'music/{name}')

        await h.scanner.scan()
        h.extractor.read.clear()
        h.events.clear()
        return share_id

    async def refresh(self, h: Harness, share_id: int, *paths: str) -> ScanResult:
        return await h.scanner.request([], parts={share_id: {tuple(path.split('/')) for path in paths}})

    async def test_only_what_is_asked_for_is_looked_at(self, h: Harness, music: int):
        for name in ('new', 'a/new', 'a/b/new', 'ab/new'):
            h.write(f'music/{name}')

        (h.root / 'music/a/1').unlink()
        (h.root / 'music/ab/1').unlink()
        result = await self.refresh(h, music, 'a')

        assert set(await h.files(music)) == {'1', 'a\\2', 'a\\b\\1', 'a\\new', 'a\\b\\new', 'ab\\1'}
        assert (result.shares[0].added, result.shares[0].removed) == (2, 1)
        assert result.shares[0].status is ShareStatus.READY
        assert h.extractor.read == ['new', 'new']

    async def test_a_file(self, h: Harness, music: int):
        h.write('music/a/1', 'xx')
        h.write('music/a/2', 'xx')
        h.write('music/a/b/new')

        await self.refresh(h, music, 'a/1', 'a/b/new')

        files = await h.files(music)
        assert (files['a\\1'], files['a\\2'], files['a\\b\\new']) == (2, 1, 1)

    async def test_what_is_gone(self, h: Harness, music: int):
        shutil.rmtree(h.root / 'music/a')
        (h.root / 'music/1').unlink()

        await self.refresh(h, music, 'a/1')
        assert set(await h.files(music)) == {'1', 'a\\2', 'a\\b\\1', 'ab\\1'}

        await self.refresh(h, music, 'a', '1')
        assert set(await h.files(music)) == {'ab\\1'}

    async def test_others_only_have_to_see_right_away_what_is_gone(self, h: Harness, music: int):
        h.write('music/a/new')
        await self.refresh(h, music, 'a/new')
        assert h.may_wait

        h.write('music/a/newer')
        (h.root / 'music/a/new').unlink()
        await self.refresh(h, music, 'a')
        assert not h.may_wait

        h.write('music/a/newest')
        await h.scanner.scan()
        assert not h.may_wait

    async def test_the_rules_count(self, h: Harness, music: int):
        h.write('music/Thumbs.db/1')
        h.write('music/a/Thumbs.db')

        await self.refresh(h, music, 'Thumbs.db/1', 'a/Thumbs.db')

        assert len(await h.files(music)) == 5

    @pytest.mark.skipif(sys.platform == 'win32' or os.geteuid() == 0, reason="the permissions do not stop this user")
    async def test_a_folder_that_cannot_be_read(self, h: Harness, music: int):
        (h.root / 'music/a').chmod(0)
        try:
            await self.refresh(h, music, 'a/1', 'a/b')

        finally:
            (h.root / 'music/a').chmod(0o700)

        assert len(await h.files(music)) == 5

    async def test_it_does_not_count_as_a_scan(self, h: Harness, music: int):
        other = await h.share('other')
        h.write('other/1')
        h.write('other/2')

        result = await self.refresh(h, other, '1')

        assert result.shares[0].status is ShareStatus.PENDING_SCAN
        assert h.states[other].scanned_at is None
        assert await h.files(other) == {'1': 1}

    async def test_with_a_scan_of_all_of_it(self, h: Harness, music: int):
        h.write('music/new')
        parts = h.scanner.request([], parts={music: {('a',)}})
        whole = h.scanner.request([music])

        assert await parts is await whole
        assert 'new' in await h.files(music)


class TestWhatCannotBeRead:
    async def test_the_directory_itself(self, h: Harness, music: int):
        h.write('music/a')
        await h.scanner.scan()
        (h.root / 'music').rename(h.root / 'away')

        result = await h.scanner.scan()

        assert result.shares[0].status is ShareStatus.UNAVAILABLE
        assert h.states[music].error is not None
        assert await h.files(music) == {'a': 1}

        (h.root / 'away').rename(h.root / 'music')
        h.extractor.read.clear()
        assert (await h.scanner.scan()).shares[0].status is ShareStatus.READY
        assert h.states[music].error is None
        assert h.extractor.read == []

    @pytest.fixture
    def mounts(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> set[str]:
        """Where a disk is mounted"""
        mounts = {str(h.root.resolve())}
        monkeypatch.setattr(os.path, 'ismount', lambda path: str(path) in mounts)
        return mounts

    def unmount(self, h: Harness, mounts: set[str], name: str = 'music') -> None:
        """It leaves an empty folder"""
        (h.root / name).rename(h.root / 'disk')
        (h.root / name).mkdir()
        mounts.discard(str((h.root / name).resolve()))

    def mount(self, h: Harness, mounts: set[str], name: str = 'music') -> None:
        (h.root / name).rmdir()
        (h.root / 'disk').rename(h.root / name)
        mounts.add(str((h.root / name).resolve()))

    @pytest.mark.parametrize('restarted', [False, True])
    @pytest.mark.parametrize('part', [False, True])
    async def test_the_disk_is_not_mounted(
        self, h: Harness, music: int, mounts: set[str], part: bool, restarted: bool
    ):
        """The folder that it was mounted on is there, and empty"""
        mounts.add(str((h.root / 'music').resolve()))
        other = await h.share('other')
        h.write('music/a/1')
        h.write('other/2')
        await h.scanner.scan()
        self.unmount(h, mounts)
        if restarted:
            await h.scanner.close()
            h.scanner = h.make()
            await h.reload()

        for _ in range(2):
            if part:
                # As when somebody asks for a file that is not there
                result = await h.scanner.request([], parts={music: {('a', '1')}})
            else:
                result = await h.scanner.scan()

            status = {share.share_id: share.status for share in result.shares}
            assert status == {music: ShareStatus.UNAVAILABLE} | ({} if part else {other: ShareStatus.READY})
            assert 'nothing is mounted' in (h.states[music].error or '')
            assert h.states[other].error is None
            assert (await h.files(music), await h.files(other)) == ({'a\\1': 1}, {'2': 1})

        self.mount(h, mounts)
        h.extractor.read.clear()
        await h.scanner.scan()
        assert h.states[music].error is None
        assert (await h.files(music), h.extractor.read) == ({'a\\1': 1}, [])

    async def test_a_directory_on_a_disk_that_is_not_mounted(self, h: Harness, mounts: set[str]):
        """The same folder is on the disk below it, and empty"""
        (h.root / 'usb').mkdir()
        mounts.add(str((h.root / 'usb').resolve()))
        share_id = await h.share('usb/music')
        h.write('usb/music/1')
        await h.scanner.scan()
        self.unmount(h, mounts, 'usb')
        (h.root / 'usb/music').mkdir()

        assert (await h.scanner.scan()).shares[0].status is ShareStatus.UNAVAILABLE
        assert await h.files(share_id) == {'1': 1}

    async def test_a_first_scan_that_did_not_end(self, h: Harness, music: int, mounts: set[str]):
        """What it found is not lost either"""
        mounts.add(str((h.root / 'music').resolve()))
        h.write('music/1')
        h.extractor.before = gate = Gate()
        waiting = h.scanner.request()
        await eventually(gate.reached.is_set)
        cancelling = asyncio.ensure_future(h.scanner.cancel())
        await let_the_loop_run()
        gate.release.set()
        await cancelling
        assert (await waiting).cancelled
        h.extractor.before = lambda path: None
        self.unmount(h, mounts)

        assert (await h.scanner.scan()).shares[0].status is ShareStatus.UNAVAILABLE
        assert set(await h.files(music)) == {'1'}

    @pytest.mark.parametrize('how', ['emptied', 'made again', 'on a disk', 'no disk known'])
    async def test_a_directory_that_is_empty_now(self, h: Harness, music: int, mounts: set[str], how: str):
        if how == 'on a disk':
            mounts.add(str((h.root / 'music').resolve()))
        elif how == 'no disk known':
            mounts.clear()

        file = h.write('music/1')
        await h.scanner.scan()
        file.unlink()
        if how == 'made again':
            (h.root / 'music').rmdir()
            (h.root / 'music').mkdir()

        for _ in range(2):
            assert (await h.scanner.scan()).shares[0].status is ShareStatus.READY
            assert (await h.files(music), h.states[music].error) == ({}, None)

    @pytest.mark.parametrize('there', ['a file', 'a hidden file', 'a folder'])
    async def test_what_the_disk_covered(self, h: Harness, music: int, mounts: set[str], there: str):
        """The folder that it was mounted on is not always empty"""
        mounts.add(str((h.root / 'music').resolve()))
        h.write('music/1')
        await h.scanner.scan()
        self.unmount(h, mounts)
        below = h.root / 'music' / ('.marker' if there == 'a hidden file' else '2')
        below.mkdir() if there == 'a folder' else below.write_text('x')

        for _ in range(2):
            assert (await h.scanner.scan()).shares[0].status is ShareStatus.UNAVAILABLE
            assert 'nothing is mounted' in (h.states[music].error or '')
            assert await h.files(music) == {'1': 1}

        below.rmdir() if there == 'a folder' else below.unlink()
        self.mount(h, mounts)
        h.extractor.read.clear()
        assert (await h.scanner.scan()).shares[0].status is ShareStatus.READY
        assert (await h.files(music), h.extractor.read) == ({'1': 1}, [])

    async def test_files_that_were_moved_to_another_disk(self, h: Harness, music: int, mounts: set[str]):
        """Nothing tells that from a disk that is gone, so whoever did it adds
        the directory again
        """
        mounts.add(str((h.root / 'music').resolve()))
        h.write('music/1')
        await h.scanner.scan()
        self.unmount(h, mounts)
        h.write('music/2')
        assert (await h.scanner.scan()).shares[0].status is ShareStatus.UNAVAILABLE

        await h.index.remove_share(music)
        del h.targets[music]
        again = await h.share('music')

        assert (await h.scanner.scan()).shares[0].status is ShareStatus.READY
        assert await h.files(again) == {'2': 1}

    async def test_a_directory_that_was_always_empty(self, h: Harness, music: int):
        await h.share('other')
        h.write('other/1')
        for _ in range(2):
            result = await h.scanner.scan()
            assert [share.status for share in result.shares] == [ShareStatus.READY] * 2

        assert await h.files(music) == {}

    async def test_an_empty_folder_in_it(self, h: Harness, music: int, monkeypatch: pytest.MonkeyPatch):
        """Also when the folders are read one by one"""
        monkeypatch.setattr(scanner_module, 'READ_FOLDERS', 1)
        h.write('music/a/1')
        h.write('music/b/2')
        await h.scanner.scan()
        (h.root / 'music/a/1').unlink()

        assert (await h.scanner.scan()).shares[0].status is ShareStatus.READY
        assert await h.files(music) == {'b\\2': 1}

    @pytest.mark.parametrize('left', ['Thumbs.db', 'folder'])
    async def test_a_directory_with_nothing_to_share_any_more(self, h: Harness, music: int, left: str):
        """There is something in it, so it is there"""
        h.write('music/a')
        await h.scanner.scan()
        (h.root / 'music/a').unlink()
        if left == 'folder':
            (h.root / 'music/folder').mkdir()
        else:
            h.write(f'music/{left}')

        assert (await h.scanner.scan()).shares[0].status is ShareStatus.READY
        assert await h.files(music) == {}

    @pytest.mark.skipif(sys.platform == 'win32' or os.geteuid() == 0, reason="the permissions do not stop this user")
    async def test_a_folder_in_it(self, h: Harness, music: int):
        h.write('music/a/1')
        h.write('music/a/b/2')
        h.write('music/ab/3')
        await h.scanner.scan()
        (h.root / 'music' / 'ab' / '3').unlink()
        (h.root / 'music' / 'a').chmod(0)
        try:
            result = await h.scanner.scan()

        finally:
            (h.root / 'music' / 'a').chmod(0o700)

        assert set(await h.files(music)) == {'a\\1', 'a\\b\\2'}
        assert (result.skipped, [issue.path.name for issue in result.errors]) == (1, ['a'])

    async def test_a_file_that_cannot_be_looked_at(self, h: Harness, music: int, monkeypatch: pytest.MonkeyPatch):
        h.write('music/a')
        h.write('music/folder/b')
        await h.scanner.scan()
        stat = Path.stat

        def fail(path: Path, **options) -> os.stat_result:
            if path.name in ('a', 'folder'):
                raise PermissionError(13, 'no')

            return stat(path, **options)

        monkeypatch.setattr(Path, 'stat', fail)
        result = await h.scanner.scan()
        monkeypatch.undo()

        assert set(await h.files(music)) == {'a', 'folder\\b'}
        assert result.skipped == 2

    async def test_a_file_that_changes_while_it_is_read(self, h: Harness, music: int):
        h.write('music/a')
        h.extractor.before = lambda path: h.write('music/a', 'xx', modified=2)

        await h.scanner.scan()
        assert (await h.index.files(music, after=0, limit=1))[0].attributes is None

        h.extractor.before = lambda path: None
        await h.scanner.scan()
        assert await h.files(music) == {'a': 2}


class TestOneAtATime:
    async def test_what_is_asked_meanwhile_is_done_together(self, h: Harness, music: int):
        other = await h.share('other')
        h.write('music/a')
        gate = Gate()
        h.extractor.before = gate
        first = asyncio.ensure_future(h.scanner.scan([music]))
        await eventually(gate.reached.is_set)

        # Not seen by the one that runs
        h.write('music/b')
        second = asyncio.ensure_future(h.scanner.scan([music]))
        third = asyncio.ensure_future(h.scanner.scan([other]))
        await let_the_loop_run()
        gate.release.set()

        assert (await first).shares[0].added == 1
        assert await second is await third
        assert {share.share_id for share in second.result().shares} == {music, other}
        assert set(await h.files(music)) == {'a', 'b'}
        assert not h.scanner.running

    async def test_a_caller_that_stops_waiting(self, h: Harness, music: int):
        h.write('music/a')
        gate = Gate()
        h.extractor.before = gate
        caller = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)

        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        gate.release.set()
        await eventually(lambda: not h.scanner.running)
        assert await h.files(music) == {'a': 1}


class TestCancelling:
    async def test_while_the_attributes_are_read(self, h: Harness, music: int):
        for name in 'abc':
            h.write(f'music/{name}')

        gate = Gate()
        h.extractor.before = gate
        running = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)
        waiting = asyncio.ensure_future(h.scanner.scan())
        await let_the_loop_run()

        cancelling = asyncio.ensure_future(h.scanner.cancel())
        await let_the_loop_run()
        assert not cancelling.done()
        gate.release.set()
        await cancelling

        assert not h.scanner.running
        assert (await running).cancelled and (await waiting).cancelled
        assert (await running).shares[0].status is ShareStatus.PENDING_SCAN
        # Not further than the file that it was at
        assert h.extractor.read == ['a']
        assert set(await h.files(music)) == {'a', 'b', 'c'}

        h.extractor.before = lambda path: None
        result = await h.scanner.scan()
        assert await h.files(music) == {'a': 1, 'b': 1, 'c': 1}
        assert result.shares[0].unchanged == 3

    async def test_what_the_walk_did_not_get_to_is_not_gone(
        self, h: Harness, music: int, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(scanner_module, 'READ_FOLDERS', 1)
        for name in 'abc':
            h.write(f'music/{name}/1')

        await h.scanner.scan()
        gate = Gate()
        next_folders = scanner_module._next_folders

        def hold(folders):
            result = next_folders(folders)
            if result and result[0].folder == 'a':
                gate()

            return result

        monkeypatch.setattr(scanner_module, '_next_folders', hold)
        running = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)
        cancelling = asyncio.ensure_future(h.scanner.cancel())
        await let_the_loop_run()
        gate.release.set()
        await cancelling

        assert (await running).cancelled
        assert set(await h.files(music)) == {'a\\1', 'b\\1', 'c\\1'}

    async def test_before_it_began(self, h: Harness, music: int):
        asked = h.scanner.request()
        await h.scanner.cancel()

        assert (await asked).cancelled
        assert not h.scanner.running
        assert not (await h.scanner.scan()).cancelled

    async def test_without_a_scan(self, h: Harness):
        await h.scanner.cancel()

    async def test_the_scope_closes(self, h: Harness, music: int, clock: ManualClock):
        scope = TaskScope('own', strict=True, clock=clock)
        h.scope = scope
        scanner = h.make()
        gate = Gate()
        h.write('music/a')
        h.extractor.before = gate
        running = scanner.request()
        await eventually(gate.reached.is_set)
        waiting = scanner.request()
        gate.release.set()

        await scope.close(5)

        assert running.result().cancelled and waiting.result().cancelled
        await scanner.close()


class TestStages:
    """The files of all shares are known before any attribute is read"""

    async def test_the_last_share_does_not_wait_for_the_attributes_of_the_first(self, h: Harness, music: int):
        photos = await h.share('photos')
        h.write('music/a')
        h.write('photos/b')
        gate = Gate()
        h.extractor.before = gate
        statuses: list[frozenset[int]] = []
        h.scanner.set_status_listener(lambda share_id: statuses.append(h.scanning))

        running = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)

        assert await h.files(photos) == {'b': None}
        assert h.changes == 2
        assert h.scanning == {music, photos}
        h.extractor.before = lambda path: None
        gate.release.set()
        result = await running

        assert [share.status for share in result.shares] == [ShareStatus.READY] * 2
        assert result.metadata_read == 2
        assert await h.files(photos) == {'b': 1}
        assert statuses[-2:] == [{photos}, frozenset()]

    async def test_one_that_is_not_there_is_done_at_once(self, h: Harness, music: int):
        photos = await h.share('photos')
        (h.root / 'photos').rmdir()
        h.write('music/a')
        gate = Gate()
        h.extractor.before = gate

        running = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)
        assert h.scanning == {music}
        assert h.states[photos].error is not None
        gate.release.set()

        assert [share.status for share in (await running).shares] == [ShareStatus.READY, ShareStatus.UNAVAILABLE]

    async def test_stopping_between_the_stages(self, h: Harness, music: int):
        photos = await h.share('photos')
        h.write('music/a')
        h.write('photos/b')
        gate = Gate()
        h.extractor.before = gate
        running = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)
        cancelling = asyncio.ensure_future(h.scanner.cancel())
        await let_the_loop_run()
        h.extractor.before = lambda path: None
        gate.release.set()
        await cancelling

        assert (await running).cancelled
        assert h.scanning == frozenset()
        assert (await h.scanner.scan()).metadata_read >= 1
        assert (await h.files(music), await h.files(photos)) == ({'a': 1}, {'b': 1})

    async def test_a_share_that_changes_while_it_waits_for_the_second(self, h: Harness, music: int):
        photos = await h.share('photos')
        h.write('music/a')
        h.write('photos/b')
        h.write('photos/secret/c')
        gate = Gate()
        h.extractor.before = gate
        running = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)

        h.targets[photos] = replace(h.targets[photos], exclude=(h.root / 'photos' / 'secret',))
        await h.index.next_generation(photos)
        h.extractor.before = lambda path: None
        gate.release.set()

        assert [share.status for share in (await running).shares] == [ShareStatus.READY] * 2
        assert await h.files(photos) == {'b': 1}


class TestStoppedWhileStoring:
    """The writer does what it was given, also when the scan is cancelled"""

    @pytest.mark.parametrize('step', ['store_files', 'remove_files', 'store_attributes'])
    async def test_what_is_stored_is_counted(
        self, h: Harness, music: int, step: str, monkeypatch: pytest.MonkeyPatch
    ):
        path = h.write('music/a')
        await h.index.use_extractor(h.extractor.version)
        if step == 'remove_files':
            await h.scanner.scan()
            path.unlink()

        h.changes = h.reads = 0
        original, stored, release = getattr(h.index, step), asyncio.Event(), asyncio.Event()

        async def held(*args):
            result = await original(*args)
            stored.set()
            await release.wait()
            return result

        monkeypatch.setattr(h.index, step, held)
        running = asyncio.ensure_future(h.scanner.scan())
        await stored.wait()
        cancelling = asyncio.ensure_future(h.scanner.cancel())
        await let_the_loop_run()
        assert not cancelling.done()
        release.set()
        await cancelling

        result = await running
        share = result.shares[0]
        assert result.cancelled
        match step:
            case 'store_files':
                assert (share.added, h.changes, h.reads) == (1, 1, 0)

            case 'remove_files':
                assert (share.removed, h.changes, h.reads) == (1, 1, 0)

            case _:
                assert (result.metadata_read, h.changes, h.reads) == (1, 1, 1)

    async def test_the_database_stays_open_for_it(self, h: Harness, music: int):
        h.write('music/a')
        gate = Gate()
        h.extractor.before = gate
        running = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)

        assert h.scanner._worker is not None and h.scope._is_owning(h.scanner._worker)
        gate.release.set()
        await running


class TestChanges:
    async def test_a_readded_root_has_its_own_scan(self, h: Harness, music: int):
        gate = Gate()
        h.write('music/a')
        h.extractor.before = gate
        first = h.scanner.request()
        try:
            await eventually(gate.reached.is_set)
            old = h.states[music]
            h.states[music] = ScanState()
            await h.index.next_generation(music)
            h.scanner.rescan([music])

        finally:
            gate.release.set()

        assert (await first).shares[0].status is ShareStatus.PENDING_SCAN
        await eventually(lambda: not h.scanner.running)
        assert old.scanned_at is None
        assert h.states[music].status is ShareStatus.READY

    async def test_completion_checks_generation_even_without_files(
        self, h: Harness, music: int, monkeypatch: pytest.MonkeyPatch
    ):
        commit = h.index.set_scanned
        accepted = []

        async def change(share_id, generation, moment, rules):
            if not accepted:
                await h.index.next_generation(share_id)

            accepted.append(await commit(share_id, generation, moment, rules))
            if not accepted[-1]:
                assert (await h.index.shares())[0].scanned_at is None
                assert h.states[music].scanned_at is None

            return accepted[-1]

        monkeypatch.setattr(h.index, 'set_scanned', change)
        result = await h.scanner.scan()

        assert accepted == [False, True]
        assert result.shares[0].status is ShareStatus.READY

    async def test_a_target_changes_during_the_completion_write(
        self, h: Harness, music: int, monkeypatch: pytest.MonkeyPatch
    ):
        commit = h.index.set_scanned
        targets = []

        async def change(share_id, generation, moment, rules):
            result = await commit(share_id, generation, moment, rules)
            targets.append(rules)
            if len(targets) == 1:
                h.targets[music] = replace(h.targets[music], exclude=(h.root / 'music' / 'secret',))
                h.scanner.rescan([music])

            return result

        monkeypatch.setattr(h.index, 'set_scanned', change)
        h.write('music/secret/a')
        await h.scanner.scan()

        assert len(targets) == 2 and targets[0] != targets[1]
        assert (await h.index.shares())[0].scanned_with == targets[1]
        assert await h.files(music) == {}
        assert not h.scanner.running

    async def test_new_rules_are_scanned_when_the_scan_that_took_them_fails(
        self, h: Harness, music: int, monkeypatch: pytest.MonkeyPatch
    ):
        store, failures = h.index.store_files, [StoreError("the disk is full")]

        async def fail_once(*args, **options):
            if failures:
                raise failures.pop()

            return await store(*args, **options)

        h.write('music/a')
        gate = Gate()
        h.extractor.before = gate
        first = h.scanner.request()
        try:
            await eventually(gate.reached.is_set)
            await h.index.next_generation(music)
            h.targets[music] = replace(h.targets[music], exclude=(h.root / 'music' / 'secret',))
            h.scanner.rescan([music])
            h.write('music/b')
            monkeypatch.setattr(h.index, 'store_files', fail_once)

        finally:
            gate.release.set()

        with pytest.raises(StoreError):
            await first

        await eventually(lambda: not h.scanner.running)
        assert (await h.index.shares())[0].scanned_with == h.targets[music].fingerprint
        assert set(await h.files(music)) == {'a', 'b'}

    @pytest.mark.parametrize('request_kind', ['full', 'refresh'])
    async def test_a_retry_preserves_explicit_requests(self, h: Harness, music: int, request_kind: str):
        h.write('music/a')
        gate = Gate()
        h.extractor.before = gate
        first = h.scanner.request()
        try:
            await eventually(gate.reached.is_set)
            await h.index.next_generation(music)
            h.scanner.rescan([music])
            if request_kind == 'full':
                second = h.scanner.request([music], full=True)

            else:
                second = h.scanner.request([], parts={music: {('a',)}})

        finally:
            gate.release.set()

        assert (await first).metadata_read == 1
        assert (await second).metadata_read == (1 if request_kind == 'full' else 0)
        assert len([e for e in h.events if isinstance(e, ScanStarted)]) == 2
        assert not h.scanner.running

    async def test_new_rules_while_it_scans(self, h: Harness, music: int):
        h.write('music/a')
        h.write('music/secret/b')
        gate = Gate()
        h.extractor.before = gate
        running = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)

        h.targets[music] = replace(h.targets[music], exclude=(h.root / 'music' / 'secret',))
        await h.index.next_generation(music)
        gate.release.set()
        result = await running

        assert result.shares[0].status is ShareStatus.READY
        assert await h.files(music) == {'a': 1}
        assert result.excluded == 1

    async def test_new_rules_after_a_restart(self, h: Harness, music: int, monkeypatch: pytest.MonkeyPatch):
        h.write('music/a.nfo')
        h.write('music/b')
        await h.scanner.scan()
        await h.scanner.close()
        h.scanner = h.make()
        await h.reload()
        h.targets[music] = replace(h.targets[music], rules=ExcludeRules(names=('*.nfo',)))
        monkeypatch.setattr(scanner_module, '_next_folders', lambda folders: [])

        await h.scanner.scan()

        assert h.states[music].scanned_at == h.clock.time()
        assert 'a.nfo' not in await h.files(music)

    async def test_a_share_that_is_removed_while_it_scans(self, h: Harness, music: int):
        h.write('music/a')
        gate = Gate()
        h.extractor.before = gate
        running = asyncio.ensure_future(h.scanner.scan())
        await eventually(gate.reached.is_set)

        del h.targets[music]
        await h.index.remove_share(music)
        gate.release.set()

        assert (await running).shares[0].status is ShareStatus.PENDING_SCAN
        assert await h.index.shares() == ()


async def test_a_failure_of_the_database(h: Harness, music: int, monkeypatch: pytest.MonkeyPatch):
    async def fail(*args: object) -> None:
        raise StoreError("full")

    h.write('music/a')
    with monkeypatch.context() as patch:
        patch.setattr(h.index, 'store_files', fail)
        with pytest.raises(StoreError):
            await h.scanner.scan()

    assert isinstance(h.events[-1], ScanFinished)
    assert not (await h.scanner.scan()).cancelled
    found = await h.index.search(SearchQuery.parse('a'), shares={music}, limit=1, budget=1)
    assert [file.path for file in found] == ['a']
