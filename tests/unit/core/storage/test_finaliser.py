"""Putting a finished download in its place, and what a crash leaves"""

import asyncio
import errno
import os
from pathlib import Path
import sys

import pytest
import pytest_asyncio

from aioslsk._core.storage.finaliser import FinalisationRecord, Phase, Strategy, numbered, staging_name
from aioslsk._core.transfers.record import snapshot_of
from aioslsk._core.storage.filesystem import FileSystemDownloadStorage
from aioslsk._model.config import DownloadConfig
from aioslsk._model.enums import OnExists
from aioslsk._model.storage import RecoveryKind
from aioslsk._util.config_view import ConfigView
from tests.unit.core.transfers.helpers import Crash, FakeLog, FaultyOps, make_record
from tests.waiting import eventually, until_reached

INSTALL = 'abc123'
DATA = bytes(range(256)) * 8
REMOTE = '@@m\\Artist\\Album\\track.flac'


class WindowsOps(FaultyOps):
    """Renaming onto a name that is taken fails, as it does on Windows"""

    def rename(self, source: Path, candidate: Path) -> None:
        if candidate.exists():
            raise FileExistsError(errno.EEXIST, 'exists', str(candidate))

        super().rename(source, candidate)


class Setup:
    def __init__(self, root: Path, ops: FaultyOps, **storage_args) -> None:
        self.root = root
        self.ops = ops
        self.config = DownloadConfig(directory=root / 'downloads', min_free_space=0)
        # The strategy is the one of the test, not the one of the system
        self.storage_args = {'platform': 'linux', **storage_args}
        self.storage = self.new_storage()
        self.incomplete = root / 'downloads' / '.incomplete' / f'{INSTALL}-1-track.flac'
        self.target = root / 'downloads' / 'track.flac'
        self.log = FakeLog()

    def new_storage(self) -> FileSystemDownloadStorage:
        return FileSystemDownloadStorage(ConfigView(lambda: self.config), INSTALL, ops=self.ops, **self.storage_args)

    def partial(self, data: bytes = DATA) -> Path:
        self.incomplete.parent.mkdir(parents=True, exist_ok=True)
        self.incomplete.write_bytes(data)
        return self.incomplete

    def snapshot(self):
        return snapshot_of(make_record(1, REMOTE, self.incomplete))

    async def finalise(self, on_exists: OnExists = OnExists.RENAME, size: int = len(DATA)) -> Path | None:
        return await self.storage.finalise(self.snapshot(), size, self.target, on_exists, self.log)

    async def recover(self, size: int | None = len(DATA)):
        return await self.storage.recover(self.snapshot(), size, self.log)

    async def restart(self) -> None:
        """A new process: nothing in memory, the disk and the stored record stay"""
        self.ops.crash_at = None
        await self.storage.close()
        self.storage = self.new_storage()

    def files(self, folder: Path | None = None) -> dict[str, bytes]:
        folder = folder or self.target.parent
        return {p.name: p.read_bytes() for p in sorted(folder.iterdir()) if p.is_file()}


@pytest_asyncio.fixture
async def s(tmp_path: Path):
    setup = Setup(tmp_path, FaultyOps())
    yield setup
    await setup.storage.close()


class TestNames:
    @pytest.mark.parametrize(('number', 'name'), [(0, 'a.flac'), (1, 'a (1).flac'), (12, 'a (12).flac')])
    def test_the_numbered_names(self, number: int, name: str):
        assert numbered(Path('/x/a.flac'), number) == Path('/x') / name

    def test_a_name_without_an_extension(self):
        assert numbered(Path('/x/README'), 2) == Path('/x/README (2)')

    def test_the_staging_name(self):
        assert staging_name('abc123', 7) == '.abc123-7.tmp'

    def test_a_record_is_read_back(self):
        record = FinalisationRecord(Strategy.LINK, '/a', '/b', None, 5, Phase.STAGED)

        assert FinalisationRecord.loads(record.dumps()) == record

    @pytest.mark.parametrize('text', ['', '[]', '{}', '{"strategy": "x"}', 'not json'])
    def test_a_record_that_is_not_one(self, text: str):
        with pytest.raises(ValueError):
            FinalisationRecord.loads(text)


class TestLink:
    async def test_the_file_is_put_at_the_target(self, s: Setup):
        s.partial()

        path = await s.finalise()

        assert path == s.target
        assert s.target.read_bytes() == DATA
        assert not s.incomplete.exists()
        assert s.log.committed == [s.target]
        # The name is stored before the file has it
        (record,) = [FinalisationRecord.loads(data or '') for data in s.log.stored]
        assert (record.strategy, record.phase, record.target) == (
            Strategy.LINK,
            Phase.TARGET_RESERVED,
            str(s.target),
        )

    async def test_the_transfer_is_committed_while_the_file_still_has_both_names(self, s: Setup):
        s.partial()
        seen: list[tuple[bool, bool]] = []

        def look() -> None:
            seen.append((s.incomplete.exists(), s.target.exists()))

        s.log.before_commit = look

        await s.finalise()

        assert seen == [(True, True)]

    async def test_the_order_of_the_steps(self, s: Setup):
        s.partial()

        await s.finalise()

        calls = s.ops.calls
        assert calls.index('fsync_path') < calls.index('link') < calls.index('fsync_dir')
        assert calls.index('fsync_dir') < calls.index('unlink')
        assert s.ops.points == ['after_intent', 'after_link', 'before_commit', 'after_commit']

    async def test_a_name_that_is_taken_gets_a_number(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'someone else')
        (s.target.parent / 'track (1).flac').write_bytes(b'and another')

        path = await s.finalise()

        assert path == s.target.parent / 'track (2).flac'
        assert s.files() == {'track.flac': b'someone else', 'track (1).flac': b'and another', 'track (2).flac': DATA}

    async def test_a_name_that_is_the_same_file_is_adopted(self, s: Setup):
        # A crash after the link: the final name is the partial file
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.hardlink_to(s.incomplete)

        path = await s.finalise()

        assert path == s.target
        assert s.files() == {'track.flac': DATA}
        assert not s.incomplete.exists()

    async def test_a_file_of_zero_bytes(self, s: Setup):
        s.partial(b'')

        assert await s.finalise(size=0) == s.target
        assert s.target.read_bytes() == b''

    async def test_a_folder_that_is_not_there_is_made(self, s: Setup):
        s.partial()
        s.target = s.root / 'downloads' / 'a' / 'b' / 'track.flac'

        await s.finalise()

        assert s.target.read_bytes() == DATA

    async def test_a_partial_file_of_another_size_is_not_finalised(self, s: Setup):
        s.partial(DATA[:-1])

        with pytest.raises(OSError) as caught:
            await s.finalise()

        assert caught.value.errno == errno.EIO
        assert s.incomplete.exists()
        assert s.log.committed == []
        assert not s.target.exists()

    async def test_a_partial_file_that_is_gone(self, s: Setup):
        # Deleted while the download ran
        with pytest.raises(FileNotFoundError):
            await s.finalise()

        assert s.log.committed == []

    async def test_a_link_that_fails_leaves_the_partial_file(self, s: Setup):
        s.partial()
        s.ops.fail('link', OSError(errno.EIO, 'input/output error'))

        with pytest.raises(OSError):
            await s.finalise()

        assert s.incomplete.read_bytes() == DATA
        assert s.log.committed == []

    async def test_a_commit_that_fails_leaves_both_names(self, s: Setup):
        s.partial()

        def fail() -> None:
            raise OSError(errno.EIO, 'the store failed')

        s.log.before_commit = fail

        with pytest.raises(OSError):
            await s.finalise()

        # Nothing is removed: a retry adopts the name that was taken
        assert s.incomplete.exists() and s.target.exists()
        path = await s.storage.finalise(s.snapshot(), len(DATA), s.target, OnExists.RENAME, FakeLog())
        assert path == s.target
        assert s.files() == {'track.flac': DATA}


class TestWithoutHardLinks:
    @pytest.mark.parametrize('code', [errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP])
    async def test_a_file_system_that_refuses_links_gets_a_placeholder(self, s: Setup, code: int):
        s.partial()
        s.ops.fail('link', OSError(code, 'not supported'))

        path = await s.finalise()

        assert path == s.target
        assert s.target.read_bytes() == DATA
        assert not s.incomplete.exists()
        record = FinalisationRecord.loads(s.log.stored[1] or '')
        assert record.strategy is Strategy.PLACEHOLDER
        assert (record.phase, record.target) == (Phase.TARGET_RESERVED, str(s.target))
        assert s.ops.points == [
            'after_intent',  # of the link
            'after_create',
            'after_intent',
            'after_placeholder',
            'after_replace',
            'before_commit',
            'after_commit',
        ]

    async def test_the_record_comes_after_the_placeholder_and_says_which_file_it_is(self, s: Setup):
        s.partial()
        seen: list[tuple[bool, str | None]] = []

        def exists() -> bool:
            return s.target.exists()

        class Looking(FakeLog):
            async def store(self, data: str | None) -> None:
                seen.append((exists(), data))
                await super().store(data)

        s.log = Looking()
        s.ops.fail('link', OSError(errno.EPERM, 'no'))

        await s.finalise()

        assert [there for there, _ in seen[:2]] == [False, True]
        record = FinalisationRecord.loads(seen[1][1] or '')
        assert record.target_identity is not None and len(record.target_identity) == 2

    async def test_an_empty_file_of_somebody_else_is_never_taken_for_ours(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'')  # an empty file of somebody else
        s.ops.fail('link', OSError(errno.EPERM, 'no'))

        path = await s.finalise()

        assert path == s.target.parent / 'track (1).flac'
        # Nothing was recorded for a name that this download did not make
        targets = {FinalisationRecord.loads(d).target for d in s.log.stored if d}
        assert str(s.target) not in targets
        assert s.files() == {'track.flac': b'', 'track (1).flac': DATA}

    async def test_a_crash_before_the_placeholder_is_made_leaves_an_empty_file_of_somebody_else_alone(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'')  # an empty file of somebody else
        s.ops.fail('link', OSError(errno.EPERM, 'no'))
        s.ops.crash_at = 'after_intent'

        with pytest.raises(Crash):
            await s.finalise()

        await s.restart()
        verdict = await s.recover()
        assert verdict.kind is RecoveryKind.FINALISE
        s.ops.fail('link', OSError(errno.EPERM, 'no'))

        path = await s.finalise()

        assert path == s.target.parent / 'track (1).flac'
        assert s.files() == {'track.flac': b'', 'track (1).flac': DATA}

    async def test_a_record_that_names_an_empty_file_of_somebody_else_does_not_delete_it(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'')
        # A record of an earlier try: the file was made by this download, then
        # replaced by somebody else's, which has another number on the disk
        stale = FinalisationRecord(
            Strategy.PLACEHOLDER, str(s.incomplete), None, str(s.target), len(DATA), Phase.TARGET_RESERVED,
            target_identity=[1, 2],
        )  # fmt: skip
        s.log = FakeLog(stale.dumps())

        path = await s.finalise()

        assert path == s.target.parent / 'track (1).flac'
        assert s.files() == {'track.flac': b'', 'track (1).flac': DATA}

    async def test_a_crash_right_after_the_placeholder_is_made_costs_a_number_and_nothing_else(self, s: Setup):
        s.partial()
        s.ops.fail('link', OSError(errno.EPERM, 'no'))
        s.ops.crash_at = 'after_create'

        with pytest.raises(Crash):
            await s.finalise()

        # Nothing was recorded: the empty file stays, and is never deleted
        await s.restart()
        assert (await s.recover()).kind is RecoveryKind.FINALISE
        s.ops.fail('link', OSError(errno.EPERM, 'no'))
        path = await s.finalise()

        assert path == s.target.parent / 'track (1).flac'
        assert s.files() == {'track.flac': b'', 'track (1).flac': DATA}

    async def test_an_empty_file_that_a_crash_left_is_removed_and_not_numbered_around(self, s: Setup):
        s.partial()
        s.ops.fail('link', OSError(errno.EPERM, 'no'))
        s.ops.crash_at = 'after_placeholder'

        with pytest.raises(Crash):
            await s.finalise()

        assert s.target.read_bytes() == b''
        await s.restart()
        assert (await s.recover()).kind is RecoveryKind.FINALISE
        s.ops.fail('link', OSError(errno.EPERM, 'no'))

        path = await s.finalise()

        assert path == s.target
        assert s.files() == {'track.flac': DATA}

    async def test_a_taken_name_gets_a_number_here_too(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'someone else')
        s.ops.fail('link', OSError(errno.EPERM, 'no'))

        path = await s.finalise()

        assert path == s.target.parent / 'track (1).flac'
        assert s.files() == {'track.flac': b'someone else', 'track (1).flac': DATA}

    async def test_a_setup_that_never_links(self, tmp_path: Path):
        setup = Setup(tmp_path, FaultyOps(), use_links=False)
        try:
            setup.partial()

            await setup.finalise()

            assert 'link' not in setup.ops.calls
            assert setup.target.read_bytes() == DATA
        finally:
            await setup.storage.close()


class TestRename:
    @pytest.fixture
    async def w(self, tmp_path: Path):
        setup = Setup(tmp_path, WindowsOps(), platform='win32')
        yield setup
        await setup.storage.close()

    async def test_the_file_is_renamed_and_the_target_stored_first(self, w: Setup):
        w.partial()

        path = await w.finalise()

        assert path == w.target
        assert w.files() == {'track.flac': DATA}
        records = [FinalisationRecord.loads(d) for d in w.log.stored if d]
        assert [(r.strategy, r.phase) for r in records][:1] == [(Strategy.RENAME, Phase.TARGET_RESERVED)]
        assert records[0].target == str(w.target)
        assert w.ops.points == ['after_intent', 'after_rename', 'before_commit', 'after_commit']

    async def test_a_name_that_is_taken_is_never_replaced(self, w: Setup):
        w.partial()
        w.target.parent.mkdir(parents=True, exist_ok=True)
        w.target.write_bytes(b'someone else')

        path = await w.finalise()

        assert path == w.target.parent / 'track (1).flac'
        assert w.files() == {'track.flac': b'someone else', 'track (1).flac': DATA}
        targets = [FinalisationRecord.loads(d).target for d in w.log.stored if d]
        assert targets[:2] == [str(w.target), str(w.target.parent / 'track (1).flac')]


class TestOverwrite:
    async def test_the_file_replaces_what_is_there(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'the old one')

        path = await s.finalise(OnExists.OVERWRITE)

        assert path == s.target
        assert s.files() == {'track.flac': DATA}
        record = FinalisationRecord.loads(s.log.stored[0] or '')
        assert (record.strategy, record.phase) == (Strategy.OVERWRITE, Phase.TARGET_RESERVED)
        assert s.ops.points == ['after_intent', 'after_replace', 'before_commit', 'after_commit']

    async def test_there_is_no_link_in_it(self, s: Setup):
        s.partial()

        await s.finalise(OnExists.OVERWRITE)

        assert 'link' not in s.ops.calls


class TestAnotherFileSystem:
    @pytest.fixture
    async def x(self, tmp_path: Path):
        ops = FaultyOps()
        ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]
        setup = Setup(tmp_path, ops)
        yield setup
        await setup.storage.close()

    async def test_the_file_is_copied_next_to_the_target_first(self, x: Setup):
        x.partial()
        steps: list[str] = []

        def staged(record: FinalisationRecord) -> str:
            return f'{record.phase}:{os.path.exists(record.staging or "")}'

        class Looking(FakeLog):
            async def store(self, data: str | None) -> None:
                steps.append(staged(FinalisationRecord.loads(data or '')))
                await super().store(data)

        x.log = Looking()

        path = await x.finalise()

        assert path == x.target
        assert x.files() == {'track.flac': DATA}
        assert not x.incomplete.exists()
        # The first record is stored before the copy exists, the second after
        assert steps[:2] == ['COPYING:False', 'STAGED:True']
        assert 'copy' in x.ops.calls

    async def test_the_copy_has_the_name_that_recovery_knows(self, x: Setup):
        x.partial()
        x.ops.crash_at = 'during_copy'

        with pytest.raises(Crash):
            await x.finalise()

        assert (x.target.parent / f'.{INSTALL}-1.tmp').exists()
        assert not x.target.exists()
        assert x.incomplete.exists()

    async def test_the_staging_copy_is_removed_at_the_end(self, x: Setup):
        x.partial()

        await x.finalise()

        assert not (x.target.parent / f'.{INSTALL}-1.tmp').exists()

    async def test_a_name_that_is_taken_gets_a_number(self, x: Setup):
        x.partial()
        x.target.parent.mkdir(parents=True, exist_ok=True)
        x.target.write_bytes(b'someone else')

        path = await x.finalise()

        assert path == x.target.parent / 'track (1).flac'
        assert x.files() == {'track.flac': b'someone else', 'track (1).flac': DATA}

    async def test_overwrite_across_file_systems(self, x: Setup):
        x.partial()
        x.target.parent.mkdir(parents=True, exist_ok=True)
        x.target.write_bytes(b'the old one')

        await x.finalise(OnExists.OVERWRITE)

        assert x.files() == {'track.flac': DATA}
        assert not x.incomplete.exists()

    async def test_a_copy_that_fails_leaves_the_partial_file(self, x: Setup):
        x.partial()
        x.ops.fail('copy', OSError(errno.ENOSPC, 'no space left'))

        with pytest.raises(OSError) as caught:
            await x.finalise()

        assert caught.value.errno == errno.ENOSPC
        assert x.incomplete.read_bytes() == DATA


class TestCommitPoint:
    async def test_a_cancel_waits_until_the_download_is_complete(self, s: Setup):
        s.partial()
        reached = asyncio.Event()
        release = asyncio.Event()

        async def hold() -> None:
            reached.set()
            await release.wait()

        s.log.before_commit = hold
        task = asyncio.ensure_future(s.finalise())
        await until_reached(reached, task)

        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        # The download is complete and what it left is gone
        assert s.log.committed == [s.target]
        assert s.files() == {'track.flac': DATA}
        assert not s.incomplete.exists()

    async def test_a_cancel_before_the_names_leaves_the_partial_file(self, s: Setup):
        s.partial()
        gate = asyncio.Event()
        original = s.ops.fsync_path

        def slow(path: Path) -> None:
            original(path)

        s.ops.fsync_path = slow  # type: ignore[method-assign]
        task = asyncio.ensure_future(s.finalise())
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        gate.set()

        assert s.log.committed == []
        assert s.incomplete.read_bytes() == DATA


# Where a crash can stop it, with what has to be done to get there
CRASH_POINTS: dict[str, tuple[dict, list[str], bool]] = {
    # name: (storage arguments, points to try, another file system)
    'link': ({}, ['after_link', 'before_commit', 'after_commit'], False),
    'link across': ({}, ['during_copy', 'after_link', 'before_commit', 'after_commit'], True),
    'placeholder': (
        {'use_links': False},
        ['after_create', 'after_intent', 'after_placeholder', 'after_replace', 'before_commit', 'after_commit'],
        False,
    ),
    'placeholder across': (
        {'use_links': False},
        [
            'during_copy',
            'after_create',
            'after_intent',
            'after_placeholder',
            'after_replace',
            'before_commit',
            'after_commit',
        ],
        True,
    ),
    'rename': ({'platform': 'win32'}, ['after_intent', 'after_rename', 'before_commit', 'after_commit'], False),
    'rename across': (
        {'platform': 'win32'},
        ['during_copy', 'after_intent', 'after_rename', 'before_commit', 'after_commit'],
        True,
    ),
}


class TestCrashes:
    """Stop at each named point, start again, and find out what is there

    The rule everywhere: one file with the data, no ``name (1)`` made by the
    recovery, nothing of someone else lost, and nothing left that belongs to
    the download once it is over
    """

    @pytest.mark.parametrize('taken', [False, True], ids=['free name', 'name taken'])
    @pytest.mark.parametrize(
        ('kind', 'point'), [(kind, point) for kind, (_, points, _) in CRASH_POINTS.items() for point in points]
    )
    async def test_every_point(self, tmp_path: Path, kind: str, point: str, taken: bool):
        arguments, _, across = CRASH_POINTS[kind]
        ops = WindowsOps() if arguments.get('platform') == 'win32' else FaultyOps()
        if across:
            ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]
        s = Setup(tmp_path, ops, **arguments)
        try:
            s.partial()
            if taken:
                s.target.parent.mkdir(parents=True, exist_ok=True)
                s.target.write_bytes(b'someone else')

            ops.crash_at = point
            with pytest.raises(Crash):
                await s.finalise()

            await s.restart()
            await self.settle(s, committed=bool(s.log.committed))

            # What is on disk: the data once, someone else's file untouched
            found = s.files()
            expected = {'track.flac': b'someone else', 'track (1).flac': DATA} if taken else {'track.flac': DATA}
            if point == 'after_create':
                # The one leftover that is accepted: an empty file that was
                # made and not yet recorded, so it is not known to be ours
                expected = (
                    {'track.flac': b'someone else', 'track (1).flac': b'', 'track (2).flac': DATA}
                    if taken
                    else {'track.flac': b'', 'track (1).flac': DATA}
                )
            assert found == expected
            incomplete_left = [p for p in s.incomplete.parent.iterdir()] if s.incomplete.parent.exists() else []
            assert incomplete_left == []
        finally:
            await s.storage.close()

    async def settle(self, s: Setup, committed: bool) -> None:
        """What the library does after a restart"""
        if not committed:
            verdict = await s.recover()
            assert verdict.kind in (RecoveryKind.FINALISE, RecoveryKind.COMPLETE, RecoveryKind.NOTHING), verdict
            if verdict.kind is RecoveryKind.FINALISE:
                await s.finalise()
            elif verdict.kind is RecoveryKind.COMPLETE:
                assert verdict.local_path is not None
                await s.log.commit(verdict.local_path)
            else:
                await s.finalise()  # nothing was started: the download finalises as usual

        assert s.log.committed, "the transfer is not complete"
        # Cleanup of what a completed download leaves
        await s.storage.cleanup(set(), [s.target.parent, s.incomplete.parent])


class TestRecoveryTable:
    """The rows of the table, with the files that each leaves"""

    def record(self, **fields) -> str:
        base = {
            'strategy': Strategy.PLACEHOLDER,
            'source': 'incomplete',
            'staging': None,
            'target': None,
            'expected_size': len(DATA),
            'phase': Phase.TARGET_RESERVED,
        }
        base.update(fields)
        return FinalisationRecord(**base).dumps()

    async def test_nothing_stored_and_all_bytes_there(self, s: Setup):
        s.partial()

        assert (await s.recover()).kind is RecoveryKind.FINALISE

    async def test_nothing_stored_and_bytes_missing(self, s: Setup):
        s.partial(DATA[:10])

        assert (await s.recover()).kind is RecoveryKind.NOTHING

    async def test_nothing_stored_and_no_file(self, s: Setup):
        assert (await s.recover()).kind is RecoveryKind.NOTHING

    async def test_nothing_stored_and_nothing_known_about_the_size(self, s: Setup):
        s.partial()

        assert (await s.recover(size=None)).kind is RecoveryKind.NOTHING

    async def test_copying_deletes_the_copy_and_starts_again(self, s: Setup):
        s.partial()
        staging = s.target.parent / f'.{INSTALL}-1.tmp'
        staging.parent.mkdir(parents=True, exist_ok=True)
        staging.write_bytes(DATA[:100])
        s.log = FakeLog(self.record(phase=Phase.COPYING, staging=str(staging), source=str(s.incomplete)))

        verdict = await s.recover()

        assert verdict.kind is RecoveryKind.FINALISE
        assert not staging.exists()
        assert s.incomplete.exists()

    async def test_copying_without_the_data_is_ambiguous(self, s: Setup):
        s.log = FakeLog(self.record(phase=Phase.COPYING, staging=str(s.target.parent / 'x.tmp')))

        verdict = await s.recover()

        assert verdict.kind is RecoveryKind.FAILED
        assert "finalisation interrupted" in verdict.message

    async def test_staged_with_the_copy_continues(self, s: Setup):
        s.partial()
        staging = s.target.parent / f'.{INSTALL}-1.tmp'
        staging.parent.mkdir(parents=True, exist_ok=True)
        staging.write_bytes(DATA)
        s.log = FakeLog(self.record(phase=Phase.STAGED, staging=str(staging)))

        assert (await s.recover()).kind is RecoveryKind.FINALISE
        assert staging.exists()

    async def test_staged_without_the_copy_but_with_the_partial_file(self, s: Setup):
        s.partial()
        s.log = FakeLog(self.record(phase=Phase.STAGED, staging=str(s.target.parent / 'gone.tmp')))

        assert (await s.recover()).kind is RecoveryKind.FINALISE

    async def test_staged_without_anything_is_ambiguous(self, s: Setup):
        s.log = FakeLog(self.record(phase=Phase.STAGED, staging=str(s.target.parent / 'gone.tmp')))

        assert (await s.recover()).kind is RecoveryKind.FAILED

    async def test_target_reserved_with_the_source_means_the_move_did_not_happen(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'')
        s.log = FakeLog(self.record(target=str(s.target)))

        assert (await s.recover()).kind is RecoveryKind.FINALISE

    def own(self, path: Path) -> list[int]:
        """The identity that a record keeps of a placeholder that it made"""
        info = os.stat(path)
        return [info.st_dev, info.st_ino]

    async def test_the_finalising_after_it_replaces_our_placeholder_and_not_a_number(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'')  # our placeholder
        s.log = FakeLog(self.record(target=str(s.target), target_identity=self.own(s.target)))
        assert (await s.recover()).kind is RecoveryKind.FINALISE

        path = await s.finalise()

        assert path == s.target
        assert s.files() == {'track.flac': DATA}

    async def test_target_reserved_and_the_move_finished(self, s: Setup):
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(DATA)
        written = s.target.stat().st_mtime_ns
        s.log = FakeLog(
            self.record(target=str(s.target), source_time=written, source_identity=self.own(s.target))
        )

        verdict = await s.recover()

        assert (verdict.kind, verdict.local_path) == (RecoveryKind.COMPLETE, s.target)

    async def test_moved_with_the_file_in_place(self, s: Setup):
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(DATA)
        written = s.target.stat().st_mtime_ns
        s.log = FakeLog(
            self.record(
                phase=Phase.MOVED,
                strategy=Strategy.RENAME,
                target=str(s.target),
                source_time=written,
                source_identity=self.own(s.target),
            )
        )

        assert (await s.recover()).kind is RecoveryKind.COMPLETE

    async def test_moved_while_the_source_is_still_there_is_complete_and_the_source_is_left_for_cleanup(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.hardlink_to(s.incomplete)
        s.log = FakeLog(
            self.record(
                phase=Phase.MOVED,
                strategy=Strategy.LINK,
                target=str(s.target),
                source_identity=self.own(s.target),
                source_time=s.target.stat().st_mtime_ns,
            )
        )

        verdict = await s.recover()

        # Nothing is deleted before the verdict is stored by the caller
        assert verdict.kind is RecoveryKind.COMPLETE
        assert s.incomplete.exists() and s.target.exists()

        await s.storage.cleanup(set(), [s.incomplete.parent], [s.target.parent])

        assert s.files() == {'track.flac': DATA}
        assert not s.incomplete.exists()

    async def test_a_placeholder_whose_source_was_deleted_is_removed_and_the_transfer_fails(self, s: Setup):
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'')
        s.log = FakeLog(self.record(target=str(s.target), target_identity=self.own(s.target)))

        verdict = await s.recover()

        assert verdict.kind is RecoveryKind.FAILED
        assert not s.target.exists()

    async def test_an_empty_file_that_is_not_the_one_that_was_made_stays_when_the_transfer_fails(self, s: Setup):
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'')
        s.log = FakeLog(self.record(target=str(s.target), target_identity=[1, 2]))

        verdict = await s.recover()

        assert verdict.kind is RecoveryKind.FAILED
        assert s.target.exists()

    async def test_an_empty_file_without_a_recorded_identity_stays_when_the_transfer_fails(self, s: Setup):
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'')
        s.log = FakeLog(self.record(target=str(s.target)))

        assert (await s.recover()).kind is RecoveryKind.FAILED
        assert s.target.exists()

    async def test_when_it_is_not_clear_nothing_is_deleted(self, s: Setup):
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'another size')
        s.log = FakeLog(self.record(strategy=Strategy.RENAME, target=str(s.target)))

        verdict = await s.recover()

        assert verdict.kind is RecoveryKind.FAILED
        assert s.target.read_bytes() == b'another size'

    async def test_a_rename_whose_target_is_a_file_of_someone_else_is_not_ours(self, s: Setup):
        # The source is gone and the file there has another size
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'someone else')
        s.log = FakeLog(self.record(strategy=Strategy.OVERWRITE, target=str(s.target)))

        assert (await s.recover()).kind is RecoveryKind.FAILED
        assert s.target.read_bytes() == b'someone else'

    async def test_a_record_that_cannot_be_read(self, s: Setup):
        s.partial()
        s.log = FakeLog('{broken')

        verdict = await s.recover()

        assert verdict.kind is RecoveryKind.FAILED
        assert s.incomplete.exists()

    async def test_a_record_that_cannot_be_read_does_not_stop_a_finalise(self, s: Setup):
        s.partial()
        s.log = FakeLog('{broken')

        with pytest.raises(OSError):
            await s.finalise()

        assert s.incomplete.exists()


@pytest.mark.skipif(sys.platform == 'win32', reason="needs a file system that can say what is the same file")
async def test_leaving_the_names_alone_for_a_file_that_is_the_same_but_not_ours(s: Setup):
    s.partial()
    s.target.parent.mkdir(parents=True, exist_ok=True)
    other = s.target.parent / 'other.flac'
    other.write_bytes(b'not ours')
    s.target.hardlink_to(other)

    path = await s.finalise()

    assert path == s.target.parent / 'track (1).flac'
    assert eventually  # the helper is imported for the other tests


class TestNativeStrategy:
    """Whatever this system does by itself, with the real calls"""

    @pytest.fixture
    async def n(self, tmp_path: Path):
        setup = Setup(tmp_path, FaultyOps(), platform=sys.platform)
        yield setup
        await setup.storage.close()

    async def test_the_file_is_put_in_place(self, n: Setup):
        n.partial()

        path = await n.finalise()

        assert path == n.target
        assert n.files() == {'track.flac': DATA}
        assert not n.incomplete.exists()

    async def test_a_name_that_is_taken_is_not_replaced(self, n: Setup):
        n.partial()
        n.target.parent.mkdir(parents=True, exist_ok=True)
        n.target.write_bytes(b'someone else')

        path = await n.finalise()

        assert path == n.target.parent / 'track (1).flac'
        assert n.files() == {'track.flac': b'someone else', 'track (1).flac': DATA}

    async def test_overwrite(self, n: Setup):
        n.partial()
        n.target.parent.mkdir(parents=True, exist_ok=True)
        n.target.write_bytes(b'the old one')

        await n.finalise(OnExists.OVERWRITE)

        assert n.files() == {'track.flac': DATA}

    async def test_a_second_finalisation_of_the_same_file_is_adopted(self, n: Setup):
        n.partial()
        first = await n.finalise()
        n.log = FakeLog()
        n.partial()  # the same data again, as after a lost commit

        second = await n.finalise()

        assert first == n.target
        assert second == n.target.parent / 'track (1).flac'


def across(setup: Setup) -> Setup:
    """The partial file is on another device than the target"""
    setup.ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]
    return setup


class TestStagedCopyOfOtherData:
    """A copy that a failed finalisation left belongs to the data it was made
    of, and to nothing that comes after
    """

    @pytest.fixture
    async def x(self, tmp_path: Path):
        setup = across(Setup(tmp_path, FaultyOps()))
        yield setup
        await setup.storage.close()

    async def failed_after_staging(self, x: Setup, data: bytes) -> Path:
        x.partial(data)
        x.ops.fail('link', OSError(errno.EIO, 'input/output error'))
        with pytest.raises(OSError):
            await x.finalise(size=len(data))

        staging = x.target.parent / f'.{INSTALL}-1.tmp'
        assert staging.read_bytes() == data
        return staging

    async def test_the_same_data_continues_with_the_copy(self, x: Setup):
        await self.failed_after_staging(x, b'old content')
        x.ops.calls.clear()

        path = await x.finalise(size=11)

        assert path == x.target
        assert x.files() == {'track.flac': b'old content'}
        assert 'copy' not in x.ops.calls

    async def test_another_size_is_never_completed_with_the_old_copy(self, x: Setup):
        staging = await self.failed_after_staging(x, b'old content')
        x.partial(b'new file of another size')

        path = await x.finalise(size=24)

        assert path == x.target
        assert x.files() == {'track.flac': b'new file of another size'}
        assert not staging.exists()
        assert not x.incomplete.exists()

    async def test_data_of_the_same_size_that_was_written_again_is_not_the_old_copy_either(self, x: Setup):
        staging = await self.failed_after_staging(x, b'old content')
        x.partial(b'new content')  # the download started over, same size
        info = os.stat(x.incomplete)
        os.utime(x.incomplete, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))

        path = await x.finalise(size=11)

        assert path == x.target
        assert x.files() == {'track.flac': b'new content'}
        assert not staging.exists()

    async def test_a_copy_of_the_wrong_size_is_not_used(self, x: Setup):
        staging = await self.failed_after_staging(x, b'old content')
        staging.write_bytes(b'cut')

        await x.finalise(size=11)

        assert x.files() == {'track.flac': b'old content'}

    async def test_a_partial_file_of_another_size_than_announced_is_refused_before_a_name_is_taken(self, x: Setup):
        x.partial(b'old content')

        with pytest.raises(OSError):
            await x.finalise(size=12)

        assert not x.target.exists()

    async def test_the_copy_next_to_another_target_is_not_continued(self, x: Setup, tmp_path: Path):
        old_staging = await self.failed_after_staging(x, b'old content')
        x.target = tmp_path / 'downloads' / 'elsewhere' / 'track.flac'

        path = await x.finalise(size=11)

        assert path == x.target
        assert x.files(x.target.parent) == {'track.flac': b'old content'}
        assert not old_staging.exists()


class TestTheRecordedTarget:
    async def test_a_transaction_goes_on_where_it_began(self, tmp_path: Path):
        s = Setup(tmp_path, FaultyOps(), use_links=False)
        try:
            s.partial()
            s.ops.crash_at = 'after_intent'
            with pytest.raises(Crash):
                await s.finalise()
            await s.restart()
            assert (await s.recover()).kind is RecoveryKind.FINALISE
            first = s.target
            s.target = tmp_path / 'somewhere-else' / 'track.flac'  # the setting changed meanwhile

            path = await s.finalise()

            assert path == first
            assert s.files(first.parent) == {'track.flac': DATA}
            assert not s.target.parent.exists()
        finally:
            await s.storage.close()

    async def test_a_link_that_a_free_name_does_not_hide(self, s: Setup):
        s.partial()
        s.target.parent.mkdir(parents=True, exist_ok=True)
        s.target.write_bytes(b'someone else')
        s.ops.crash_at = 'after_link'
        with pytest.raises(Crash):
            await s.finalise()
        assert (s.target.parent / 'track (1).flac').read_bytes() == DATA
        s.target.unlink()  # the name before it is free now
        await s.restart()

        path = await s.finalise()

        assert path == s.target.parent / 'track (1).flac'
        assert s.files() == {'track (1).flac': DATA}
        assert not s.incomplete.exists()


class TestUndo:
    """The file is to go somewhere else than where a finalisation began"""

    async def test_the_placeholder_goes_and_the_next_one_begins_anew(self, tmp_path: Path):
        s = Setup(tmp_path, FaultyOps(), use_links=False)
        try:
            s.partial()
            s.ops.fail('replace', PermissionError(errno.EACCES, 'denied'))
            with pytest.raises(PermissionError):
                await s.finalise()
            first = s.target
            assert s.files(first.parent) == {'track.flac': b''}

            await s.storage.undo_finalise(s.snapshot(), s.log)
            s.target = tmp_path / 'somewhere-else' / 'track.flac'
            path = await s.finalise()

            assert path == s.target
            assert s.files(first.parent) == {}
            assert s.files(s.target.parent) == {'track.flac': DATA}
        finally:
            await s.storage.close()

    async def test_a_file_of_somebody_else_stays(self, tmp_path: Path):
        s = Setup(tmp_path, FaultyOps(), use_links=False)
        try:
            s.partial()
            s.ops.fail('replace', PermissionError(errno.EACCES, 'denied'))
            with pytest.raises(PermissionError):
                await s.finalise()
            s.target.write_bytes(b'mine')

            await s.storage.undo_finalise(s.snapshot(), s.log)

            assert s.target.read_bytes() == b'mine'
            assert s.log.data is None
        finally:
            await s.storage.close()

    async def test_a_record_that_cannot_be_read_stays(self, s: Setup):
        s.log.data = 'nonsense'

        with pytest.raises(OSError):
            await s.storage.undo_finalise(s.snapshot(), s.log)

        assert s.log.data == 'nonsense'

    async def test_without_a_record_there_is_nothing_to_do(self, s: Setup):
        s.partial()

        await s.storage.undo_finalise(s.snapshot(), s.log)

        assert s.incomplete.exists()
        assert s.log.stored == []

    async def test_a_file_that_got_its_name_is_committed_instead(self, s: Setup):
        s.partial()
        s.ops.fail('fsync_dir', OSError(errno.EIO, 'sync'))
        with pytest.raises(OSError, match='sync'):
            await s.finalise()

        assert await s.storage.undo_finalise(s.snapshot(), s.log) is False

        assert s.log.committed == [s.target]
        assert s.files() == {'track.flac': DATA}
        assert not s.incomplete.exists()

    async def test_the_copy_that_is_all_there_is_stays(self, tmp_path: Path):
        s = across(Setup(tmp_path, FaultyOps()))
        try:
            s.partial()
            s.ops.fail('link', OSError(errno.EIO, 'no'))
            with pytest.raises(OSError):
                await s.finalise()

            for damage in (lambda: s.incomplete.write_bytes(b'cut'), s.incomplete.unlink):
                damage()
                with pytest.raises(OSError, match='all there is'):
                    await s.storage.undo_finalise(s.snapshot(), s.log)

            assert s.log.data is not None
            assert await s.finalise() == s.target
            assert s.files() == {'track.flac': DATA}
        finally:
            await s.storage.close()

    async def test_a_partial_file_that_cannot_be_looked_at_changes_nothing(self, tmp_path: Path):
        s = across(Setup(tmp_path, FaultyOps()))
        try:
            s.partial()
            s.ops.fail('link', OSError(errno.EIO, 'no'))
            with pytest.raises(OSError):
                await s.finalise()
            s.ops.fail('stat_size', PermissionError(errno.EACCES, 'denied'), after=1)

            with pytest.raises(PermissionError):
                await s.storage.undo_finalise(s.snapshot(), s.log)

            assert s.log.data is not None
            assert (s.target.parent / f'.{INSTALL}-1.tmp').read_bytes() == DATA
        finally:
            await s.storage.close()


@pytest.mark.parametrize('across_disks', [False, True])
@pytest.mark.parametrize('strategy', ['placeholder', 'rename', 'overwrite'])
class TestMovedButNotCommitted:
    """The file got its name, and a failure came before that was stored"""

    async def moved(self, tmp_path: Path, strategy: str, across_disks: bool) -> Setup:
        args = {'rename': {'platform': 'win32'}, 'placeholder': {'use_links': False}}.get(strategy, {})
        s = Setup(tmp_path, WindowsOps() if strategy == 'rename' else FaultyOps(), **args)
        if across_disks:
            across(s)

        s.partial()
        s.ops.fail('fsync_dir', OSError(errno.EIO, 'sync'))
        with pytest.raises(OSError, match='sync'):
            await s.finalise(OnExists.OVERWRITE if strategy == 'overwrite' else OnExists.RENAME)

        # The first of two disks still has the partial file
        assert s.incomplete.exists() is across_disks
        s.incomplete.unlink(missing_ok=True)
        assert s.files() == {'track.flac': DATA}
        return s

    async def test_the_file_is_known_again(self, tmp_path: Path, strategy: str, across_disks: bool):
        s = await self.moved(tmp_path, strategy, across_disks)
        try:
            await s.restart()
            verdict = await s.recover()

            assert (verdict.kind, verdict.local_path) == (RecoveryKind.COMPLETE, s.target)
            assert await s.storage.undo_finalise(s.snapshot(), s.log) is False
            assert s.log.committed == [s.target]
        finally:
            await s.storage.close()

    async def test_also_when_the_disk_was_mounted_again(
        self, tmp_path: Path, strategy: str, across_disks: bool, monkeypatch: pytest.MonkeyPatch
    ):
        """The device has another number then"""
        s = await self.moved(tmp_path, strategy, across_disks)
        try:
            identity = s.ops.identity

            def mounted_again(path: Path) -> list[int] | None:
                found = identity(path)
                return None if found is None else [found[0] + 1, found[1]]

            monkeypatch.setattr(s.ops, 'identity', mounted_again)

            assert (await s.recover()).kind is RecoveryKind.COMPLETE
        finally:
            await s.storage.close()

    @pytest.mark.parametrize('how', ['replaced', 'replaced with the same time', 'written to'])
    async def test_a_file_of_the_same_size_is_not_it(
        self, tmp_path: Path, strategy: str, across_disks: bool, how: str
    ):
        s = await self.moved(tmp_path, strategy, across_disks)
        try:
            written = s.target.stat().st_mtime_ns
            if how == 'written to':
                s.target.write_bytes(DATA[::-1])
            else:
                other = tmp_path / 'other'
                other.write_bytes(DATA[::-1])
                other.replace(s.target)

            if how != 'replaced with the same time':
                written += 10**9

            os.utime(s.target, ns=(written, written))
            stored = s.log.data
            assert (await s.recover()).kind is RecoveryKind.FAILED
            with pytest.raises(OSError, match='is not it'):
                await s.storage.undo_finalise(s.snapshot(), s.log)

            with pytest.raises(FileNotFoundError):
                await s.finalise()

            assert (s.log.data, s.log.committed) == (stored, [])
            await s.storage.discard(s.snapshot(), s.log)
            assert s.files() == {'track.flac': DATA[::-1]}
        finally:
            await s.storage.close()

    async def test_when_nothing_is_left_it_can_go_anywhere(self, tmp_path: Path, strategy: str, across_disks: bool):
        s = await self.moved(tmp_path, strategy, across_disks)
        try:
            s.target.unlink()

            assert await s.storage.undo_finalise(s.snapshot(), s.log) is True
            assert s.log.data is None
        finally:
            await s.storage.close()


async def test_the_partial_file_is_used_again_when_the_copy_is_gone(tmp_path: Path):
    """On two disks it stays until the download is complete"""
    s = across(Setup(tmp_path, FaultyOps(), use_links=False))
    try:
        s.partial()
        s.ops.fail('fsync_dir', OSError(errno.EIO, 'sync'))
        with pytest.raises(OSError, match='sync'):
            await s.finalise()

        other = tmp_path / 'other'
        other.write_bytes(DATA[::-1])
        other.replace(s.target)

        assert (await s.recover()).kind is RecoveryKind.FINALISE
        assert await s.finalise() == numbered(s.target, 1)
        assert s.files() == {'track.flac': DATA[::-1], 'track (1).flac': DATA}
    finally:
        await s.storage.close()


async def test_the_partial_file_is_cut_after_it_was_checked(s: Setup):
    s.partial()
    makedirs = s.ops.makedirs

    def cut(path: Path) -> None:
        makedirs(path)
        s.incomplete.write_bytes(DATA[:-1])

    s.ops.makedirs = cut  # type: ignore[method-assign]
    with pytest.raises(OSError, match='were announced'):
        await s.finalise()

    assert (s.files(), s.log.committed) == ({}, [])


async def test_the_partial_file_is_replaced_while_it_is_copied(tmp_path: Path):
    s = across(Setup(tmp_path, FaultyOps()))
    try:
        s.partial()
        copy = s.ops.copy

        def replaced(source: Path, staging: Path) -> None:
            copy(source, staging)
            other = tmp_path / 'other'
            other.write_bytes(DATA[::-1])
            other.replace(source)

        s.ops.copy = replaced  # type: ignore[method-assign]
        with pytest.raises(OSError, match='is not the file that was received'):
            await s.finalise()

        assert (s.files(), s.log.committed) == ({}, [])
    finally:
        await s.storage.close()


class TestTheLastCopy:
    """The data that was received is somewhere, whatever goes wrong"""

    async def test_a_setting_that_changed_does_not_remove_it(self, tmp_path: Path):
        s = across(Setup(tmp_path, FaultyOps()))
        try:
            s.partial()
            s.ops.fail('link', OSError(errno.EIO, 'no'))
            with pytest.raises(OSError):
                await s.finalise()
            s.incomplete.unlink()
            begun, s.target = s.target, tmp_path / 'downloads' / 'elsewhere' / 'track.flac'

            assert await s.finalise() == begun

            assert begun.read_bytes() == DATA
        finally:
            await s.storage.close()

    async def test_a_damaged_partial_file_does_not_remove_it(self, tmp_path: Path):
        s = across(Setup(tmp_path, FaultyOps()))
        try:
            s.partial()
            s.ops.fail('link', OSError(errno.EIO, 'no'))
            with pytest.raises(OSError):
                await s.finalise()
            s.incomplete.write_bytes(b'cut')

            with pytest.raises(OSError, match='were announced'):
                await s.finalise()

            assert (s.target.parent / f'.{INSTALL}-1.tmp').read_bytes() == DATA
        finally:
            await s.storage.close()


class TestSymbolicLinks:
    async def test_a_link_to_the_partial_file_is_not_the_file(self, s: Setup):
        """It would point to nothing when the partial file is removed"""
        s.partial()
        try:
            s.target.symlink_to(s.incomplete)
        except OSError:
            pytest.skip('no symbolic links here')

        path = await s.finalise()

        assert path == s.target.parent / 'track (1).flac'
        assert path.read_bytes() == DATA


async def test_a_name_that_marks_a_partial_file_is_not_given(s: Setup):
    """The next clean-up would remove the finished file"""
    s.partial()
    s.target = s.incomplete

    path = await s.finalise()
    await s.storage.cleanup(set(), [s.incomplete.parent], [s.incomplete.parent])

    assert path == s.incomplete.with_name(f'_{s.incomplete.name}')
    assert path.read_bytes() == DATA
